(() => {
  const copyText = async (text) => {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  };

  // OS Install Tabs
  const osTabs = document.querySelectorAll("[data-os-tab]");
  const osCmd = document.querySelector("[data-os-cmd]");
  const osCopyBtn = document.querySelector("[data-copy-os]");
  const osFeedback = document.querySelector("[data-os-feedback]");

  osTabs.forEach((btn) => {
    btn.addEventListener("click", () => {
      osTabs.forEach((b) => b.setAttribute("aria-pressed", "false"));
      btn.setAttribute("aria-pressed", "true");
      if (osCmd) {
        osCmd.textContent = btn.dataset.cmd || "";
      }
      if (osFeedback) {
        osFeedback.textContent = "";
      }
    });
  });

  if (osCopyBtn && osCmd) {
    osCopyBtn.addEventListener("click", async () => {
      const ok = await copyText(osCmd.textContent.trim());
      if (osFeedback) {
        osFeedback.textContent = ok
          ? osCopyBtn.dataset.copied || "Copied"
          : osCopyBtn.dataset.failed || "Copy failed";
      }
    });
  }

  // Generic Copy Buttons
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (!target) return;
      const original = btn.textContent;
      const ok = await copyText(target.textContent.trim());
      btn.textContent = ok ? (btn.dataset.copied || "Copied") : original;
      window.setTimeout(() => {
        btn.textContent = original;
      }, 1600);
    });
  });

  // Workflow Switcher Tabs
  const wfTabs = document.querySelectorAll("[data-wf-tab]");
  const wfPanels = document.querySelectorAll("[data-wf-panel]");

  wfTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const id = tab.dataset.wfTab;
      wfTabs.forEach((t) => {
        const active = t === tab;
        t.setAttribute("aria-selected", active ? "true" : "false");
      });
      wfPanels.forEach((panel) => {
        panel.hidden = panel.dataset.wfPanel !== id;
      });
    });
  });

  // Search-led Nav Filter (filters API ledger rows & FAQ items)
  const searchInput = document.querySelector("[data-page-search]");
  const searchables = document.querySelectorAll("[data-searchable]");
  const emptyMsg = document.querySelector("[data-search-empty]");

  if (searchInput && searchables.length) {
    searchInput.addEventListener("input", () => {
      const q = searchInput.value.trim().toLowerCase();
      let matches = 0;
      searchables.forEach((el) => {
        const hay = (el.textContent || "").toLowerCase();
        const show = !q || hay.includes(q);
        el.hidden = !show;
        if (show) matches += 1;
      });
      if (emptyMsg) {
        emptyMsg.hidden = matches > 0;
      }
    });
  }
})();
