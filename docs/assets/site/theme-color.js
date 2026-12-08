// Material updates this tag from the header; use the page canvas instead.
{
  const meta = document.querySelector('meta[name="theme-color"]:not(#docs-theme-color)');
  if (meta) {
    const sync = () => {
      const color = getComputedStyle(document.documentElement)
        .getPropertyValue("--cognis-page-bg").trim();
      if (color && meta.content !== color) meta.content = color;
    };
    sync();
    document.getElementById("docs-theme-color")?.remove();
    new MutationObserver(sync).observe(meta, { attributeFilter: ["content"] });
  }
}
