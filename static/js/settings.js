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
              <p class="section-summary">Includes the database, stored photos, and app.env secrets.</p>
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

  // ---- AI providers and AI activity (plan §3.8, R1.8) ----
  // Labels and models are owner data: drawn with textContent only. Every
  // message shown comes from the server's fixed sentences.

  const AI_TASK_LABELS = {
    recipe_generate: "Recipe generation",
    recipe_import_page: "URL import",
    translate_terms: "Translations",
  };
  const AI_ROLES = ["fast", "quality", "vision"];
  const AI_STATE_TEXT = {
    closed: "ready",
    half_open: "ready (retrying after failures)",
    open: "paused after failures",
    misconfigured: "key or model refused: change its settings or run Test",
    no_key: "no key",
    disabled: "disabled",
    unsupported: "not supported in this version",
    boundary_violation: "blocked: its address changed",
  };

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

  async function renderAIProviders(body) {
    body.replaceChildren(el("p", { className: "dim", text: "Loading…" }));
    let providers, status;
    try {
      [providers, status] = await Promise.all([
        king.fetchJSON("/api/ai/providers"),
        king.fetchJSON("/api/ai/status"),
      ]);
    } catch (e) {
      body.replaceChildren(el("p", { className: "result err", text: e.message }));
      return;
    }
    body.replaceChildren();
    const gemini = providers.providers.find((p) => p.kind === "gemini");
    renderGeminiKey(body, gemini);
    body.appendChild(el("hr", { className: "hr-dotted" }));
    body.appendChild(el("p", { className: "eyebrow", text: "Providers" }));
    const list = el("div", { dataset: { aiProviders: "" } });
    providers.providers.forEach((p) => list.appendChild(providerCard(p, body)));
    body.appendChild(list);
    // Release 2 (plan R2.6, owner H6) adds the local-only hint here, once a
    // local provider can exist; with Gemini alone it would switch AI off.
    body.appendChild(el("p", { className: "eyebrow", text: "Status" }));
    const tasks = el("ul", { dataset: { aiStatus: "" } });
    Object.entries(status.tasks).forEach(([name, t]) => {
      const line = t.state === "ready"
        ? `ready · Sent to: ${t.provider}`
        : `${t.state} · ${t.message || ""}`;
      tasks.appendChild(el("li", { text: `${aiTaskLabel(name)}: ${line}` }));
    });
    body.appendChild(tasks);
  }

  function renderGeminiKey(body, gemini) {
    const env = data.env || {};
    const meta = env.GEMINI_API_KEY?.set
      ? `set · ${env.GEMINI_API_KEY.length} chars` : "not set";
    const input = el("input", { type: "password", id: "sec_GEMINI_API_KEY",
                                placeholder: meta, autocomplete: "off" });
    body.appendChild(el("div", { className: "kv-row" }, [
      el("span", { className: "key", text: "GEMINI_API_KEY" }), input,
    ]));
    const testBtn = el("button", { className: "btn", type: "button",
                                   dataset: { act: "test-gemini" }, text: "Test Gemini key" });
    const out = el("span", { className: "result", dataset: { result: "test-gemini" } });
    body.appendChild(el("div", { style: "display:flex; gap:.5rem; align-items:center; margin: var(--sp-2) 0;" },
                        [testBtn, out]));
    const saveBtn = el("button", { className: "btn btn-primary", type: "button",
                                   dataset: { act: "secrets-save" }, text: "Save key" });
    body.appendChild(el("div", { style: "margin-top: var(--sp-2);" }, [saveBtn]));
    body.appendChild(el("p", { className: "hint",
      text: "The key is kept in app.env and never shown again. Test checks the typed key, or the saved key when the field is empty." }));
    // A typed key is tested before it is saved (the deprecated
    // /api/settings/test/gemini, as in the setup wizard); an empty field
    // tests the saved key through the provider's own Test.
    testBtn.addEventListener("click", async () => {
      const typed = input.value;
      testBtn.disabled = true;
      out.className = "result"; out.textContent = "Testing…";
      try {
        const r = typed || !gemini
          ? await king.fetchJSON("/api/settings/test/gemini", {
              method: "POST", body: JSON.stringify(typed ? { key: typed } : {}) })
          : await king.fetchJSON(`/api/ai/providers/${gemini.id}/test`, {
              method: "POST", body: "{}" });
        out.textContent = r.message;
        out.className = "result " + (r.ok ? "ok" : "err");
      } catch (err) {
        // A server sentence (e.g. the 429 one) is shown as is; anything
        // else (no answer, a proxy's non-JSON 5xx) reads as a network error.
        out.textContent = err.data?.error ? err.message : `Network error: ${err.message}`;
        out.className = "result err";
      } finally {
        testBtn.disabled = false;
      }
    });
    saveBtn.addEventListener("click", async () => {
      const payload = {};
      if (input.value !== "") payload.GEMINI_API_KEY = input.value;
      try {
        const r = await king.fetchJSON("/api/settings/secrets", { method: "PATCH", body: JSON.stringify(payload) });
        data.env = r.env || data.env;
        king.toast(r.persisted ? "Saved." : "Saved (in-memory only — disk write failed).", r.persisted ? "success" : "error");
        renderAIProviders(body);
      } catch (e) { king.toast(e.message, "error"); }
    });
  }

  function providerCard(p, sectionBody) {
    const card = el("div", { className: "data-tool", dataset: { providerId: String(p.id) } });
    const head = el("p", {}, [el("strong", { text: p.label })]);
    head.appendChild(document.createTextNode(
      ` · ${p.kind} · ${p.locality === "hosted" ? "internet" : "local network"}` +
      ` · ${AI_STATE_TEXT[p.state] || p.state}` +
      (p.state === "no_key" ? "" : ` · key ${p.key_set ? "set" : "not set"}`)));
    card.appendChild(head);

    const enabled = el("input", { type: "checkbox", dataset: { field: "enabled" } });
    enabled.checked = !!p.enabled;
    card.appendChild(el("div", { className: "kv-row" }, [
      el("span", { className: "key", text: "enabled" }), enabled]));
    const priority = el("input", { type: "number", min: "1", max: "1000", step: "1",
                                   dataset: { field: "priority" } });
    priority.value = p.priority;
    card.appendChild(el("div", { className: "kv-row" }, [
      el("span", { className: "key", text: "priority (1 is tried first)" }), priority]));
    const models = {}, caps = {};
    AI_ROLES.forEach((role) => {
      models[role] = el("input", { type: "text", maxlength: "128", dataset: { model: role } });
      models[role].value = p.models[role] || "";
      card.appendChild(el("div", { className: "kv-row" }, [
        el("span", { className: "key", text: `${role} model` }), models[role]]));
    });
    AI_ROLES.forEach((role) => {
      caps[role] = el("input", { type: "number", min: "0", step: "1",
                                 placeholder: "no cap", dataset: { cap: role } });
      caps[role].value = p.daily_caps[role] ?? "";
      card.appendChild(el("div", { className: "kv-row" }, [
        el("span", { className: "key", text: `${role} calls per day` }), caps[role]]));
    });
    const save = el("button", { className: "btn btn-primary", type: "button",
                                dataset: { act: "provider-save" }, text: "Save" });
    const test = el("button", { className: "btn", type: "button",
                                dataset: { act: "provider-test" }, text: "Test" });
    const out = el("span", { className: "result" });
    card.appendChild(el("div", { style: "display:flex; gap:.5rem; align-items:center; margin-top: var(--sp-2);" },
                        [save, test, out]));

    save.addEventListener("click", async () => {
      const payload = { enabled: enabled.checked, models: {}, daily_caps: {} };
      const prio = Number(priority.value);
      payload.priority = Number.isInteger(prio) ? prio : priority.value;
      AI_ROLES.forEach((role) => {
        const m = models[role].value.trim();
        payload.models[role] = m || null;
        const c = caps[role].value.trim();
        payload.daily_caps[role] = c === "" ? null : (Number.isInteger(Number(c)) ? Number(c) : c);
      });
      save.disabled = true;
      try {
        await king.fetchJSON(`/api/ai/providers/${p.id}`, {
          method: "PATCH", body: JSON.stringify(payload) });
        king.toast("Saved.", "success");
        renderAIProviders(sectionBody);
      } catch (e) {
        out.className = "result err";
        out.textContent = e.data?.field ? `${e.data.field}: ${e.message}` : e.message;
      } finally { save.disabled = false; }
    });
    test.addEventListener("click", async () => {
      test.disabled = true;
      out.className = "result"; out.textContent = "Testing…";
      try {
        const r = await king.fetchJSON(`/api/ai/providers/${p.id}/test`, {
          method: "POST", body: "{}" });
        out.textContent = r.message;
        out.className = "result " + (r.ok ? "ok" : "err");
      } catch (e) {
        out.textContent = e.data?.error ? e.message : `Network error: ${e.message}`;
        out.className = "result err";
      } finally { test.disabled = false; }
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
        : r.locality === "none" ? "—" : "local network";
      const status = r.status === "refused" && r.reason ? `refused (${r.reason})` : r.status;
      // A refused run reached no provider: it has no token counts.
      const refused = r.status === "refused";
      const cells = [aiTaskLabel(r.task), r.provider || "—", where, status, String(r.n),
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

  async function renderAIActivity(body) {
    body.replaceChildren(el("p", { className: "dim", text: "Loading…" }));
    let d;
    try { d = await king.fetchJSON("/api/ai/usage"); }
    catch (e) {
      body.replaceChildren(el("p", { className: "result err", text: e.message }));
      return;
    }
    body.replaceChildren();
    [["Today (UTC)", d.today], ["Last 7 days", d.week], ["Last 30 days", d.month]]
      .forEach(([title, rows], i) => {
        body.appendChild(el("p", { className: "eyebrow",
          style: i ? "margin-top: var(--sp-3);" : "", text: title }));
        body.appendChild(activityTable(rows));
      });
    body.appendChild(el("p", { className: "eyebrow", style: "margin-top: var(--sp-3);",
                              text: "Daily limits" }));
    const limits = el("ul", { dataset: { aiLimits: "" } });
    d.tasks.forEach((t) => {
      const text = t.daily_cap === null
        ? `${aiTaskLabel(t.task)}: no limit of its own (each provider's ${t.role} cap applies)`
        : `${aiTaskLabel(t.task)}: ${t.runs_today} of ${t.daily_cap} runs today (${t.role} model)`;
      limits.appendChild(el("li", { text }));
    });
    d.providers.forEach((p) => {
      const text = p.daily_cap === null
        ? `${p.label} · ${p.role}: ${p.used_today} calls today, no cap`
        : `${p.label} · ${p.role}: ${p.used_today} of ${p.daily_cap} calls today`;
      limits.appendChild(el("li", { text }));
    });
    body.appendChild(limits);
    body.appendChild(el("p", { className: "hint",
      text: "Limits count UTC days. A run refused as busy or over a limit is listed as refused." }));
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
