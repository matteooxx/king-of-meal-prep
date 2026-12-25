// The shell: settings panel, theme choice and connection status. Lives at
// the shell level so every page gets it. The panel holds no data of its own
// and makes no request.
(function () {
  const $ = (id) => document.getElementById(id);

  function focusablePanelItems(panel) {
    return [...panel.querySelectorAll(
      "button:not([disabled]), a[href], input:not([disabled]), " +
      "select:not([disabled]), textarea:not([disabled]), " +
      "[tabindex]:not([tabindex='-1'])"
    )].filter((element) => element.offsetParent !== null);
  }

  function openPanel() {
    const panel = $("settingsPanel");
    if (!panel || !panel.hidden) return;
    panel.hidden = false;
    const scrim = $("settingsScrim");
    if (scrim) scrim.hidden = false;
    const button = $("settingsBtn");
    if (button) button.setAttribute("aria-expanded", "true");
    const close = $("settingsPanelClose");
    if (close) close.focus();
  }

  // Focus goes back to the settings button, the panel's only opener; a link
  // inside the panel closes it without moving focus (it navigates, maybe to
  // an anchor of this page, which a focus jump would scroll away from).
  function closePanel(restoreFocus = true) {
    const panel = $("settingsPanel");
    if (!panel || panel.hidden) return;
    panel.hidden = true;
    const scrim = $("settingsScrim");
    if (scrim) scrim.hidden = true;
    const button = $("settingsBtn");
    if (button) {
      button.setAttribute("aria-expanded", "false");
      if (restoreFocus) button.focus();
    }
  }

  function trapPanelKeys(e) {
    const panel = $("settingsPanel");
    if (!panel || panel.hidden) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closePanel();
      return;
    }
    if (e.key !== "Tab") return;
    const focusable = focusablePanelItems(panel);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (!panel.contains(document.activeElement)) {
      e.preventDefault();
      first.focus();
    } else if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  // Theme: System (no stored choice, the stylesheet follows the device),
  // Light or Dark (stored under king-theme-choice, forced on <html> by the
  // inline head script before paint). Nothing is written on load.
  const THEME_KEY = "king-theme-choice";
  const THEME_GROUND = { light: "#FFFFFF", dark: "#0A1B19" };

  function themeChoice() {
    let stored = null;
    try { stored = localStorage.getItem(THEME_KEY); } catch {}
    return stored === "light" || stored === "dark" ? stored : "system";
  }

  function controlChoice(control) {
    return control.type === "radio"
      ? (control.dataset.themeChoice || control.value)
      : control.dataset.themeChoice;
  }

  function reflectThemeChoice(choice) {
    document.querySelectorAll("[data-theme-choice]").forEach((control) => {
      const selected = controlChoice(control) === choice;
      if (control.type === "radio") {
        control.checked = selected;
        return;
      }
      control.classList.toggle("active", selected);
      // WCAG 4.1.2: the .active class is presentation only.
      control.setAttribute("aria-pressed", String(selected));
    });
  }

  function setThemeChoice(choice) {
    if (choice !== "light" && choice !== "dark") choice = "system";
    try {
      if (choice === "system") localStorage.removeItem(THEME_KEY);
      else localStorage.setItem(THEME_KEY, choice);
    } catch {}
    const root = document.documentElement;
    const metas = document.querySelectorAll('meta[name="theme-color"]');
    if (!CSS.supports("color", "light-dark(#000, #fff)")) {
      // No light-dark(): the page is light whatever the choice.
      delete root.dataset.theme;
      metas.forEach((meta) => { meta.content = THEME_GROUND.light; });
    } else if (choice === "system") {
      delete root.dataset.theme;
      metas.forEach((meta) => {
        const dark = (meta.getAttribute("media") || "").includes("dark");
        meta.content = dark ? THEME_GROUND.dark : THEME_GROUND.light;
      });
    } else {
      root.dataset.theme = choice;
      metas.forEach((meta) => { meta.content = THEME_GROUND[choice]; });
    }
    reflectThemeChoice(choice);
  }

  king.themeChoice = themeChoice;
  king.setThemeChoice = setThemeChoice;

  function refreshConnection() {
    const online = navigator.onLine;
    document.querySelectorAll("[data-connection-dot]").forEach((dot) => {
      dot.classList.toggle("offline", !online);
    });
    document.querySelectorAll("[data-connection-label]").forEach((label) => {
      label.textContent = online ? "Online" : "Offline";
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    const button = $("settingsBtn");
    if (button) button.addEventListener("click", openPanel);
    const close = $("settingsPanelClose");
    if (close) close.addEventListener("click", () => closePanel());
    const scrim = $("settingsScrim");
    if (scrim) scrim.addEventListener("click", () => closePanel());
    const panel = $("settingsPanel");
    if (panel) {
      panel.querySelectorAll("a[href]").forEach((link) => {
        link.addEventListener("click", () => closePanel(false));
      });
    }
    reflectThemeChoice(themeChoice());
    document.querySelectorAll("[data-theme-choice]").forEach((control) => {
      if (control.type === "radio") {
        control.addEventListener("change", () => {
          if (control.checked) setThemeChoice(controlChoice(control));
        });
      } else {
        control.addEventListener("click", () => setThemeChoice(controlChoice(control)));
      }
    });
    refreshConnection();
    window.addEventListener("online", refreshConnection);
    window.addEventListener("offline", refreshConnection);
    document.addEventListener("keydown", trapPanelKeys);
  });
})();
