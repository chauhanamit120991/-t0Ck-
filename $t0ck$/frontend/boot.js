// Strict-CSP-compatible JSX loader for Babel Standalone (avoids 'unsafe-inline')
(async function bootCapitalIntel() {
  const current = document.currentScript;
  const nonce = current ? (current.nonce || current.getAttribute("nonce") || "") : "";
  try {
    const res = await fetch("app.js?v=2.1.0", { cache: "no-store" });
    if (!res.ok) throw new Error("Failed to load app.js");
    const jsxSource = await res.text();
    const compiled = Babel.transform(jsxSource, { presets: ["react"] }).code;
    const scriptEl = document.createElement("script");
    if (nonce) {
      scriptEl.nonce = nonce;
    }
    scriptEl.textContent = compiled;
    document.head.appendChild(scriptEl);
  } catch (err) {
    console.error("Failed to bootstrap CapitalIntel UI:", err);
  }
})();
