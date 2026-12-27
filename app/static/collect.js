// Suggest page: search Seerr, add titles, or add one by name.
"use strict";
(() => {
  const { h } = WP;
  const form = document.getElementById("search"); // absent when Seerr isn't set up: titles are added by name only
  const manual = document.getElementById("manual");
  if (!form && !manual) return;
  const q = document.getElementById("q");
  const status = document.getElementById("search-status");
  const results = document.getElementById("results");
  const LISTED = { listed: "On the list", watching: "Watching now", watched: "Already watched", archived: "Removed earlier" };

  // `again`: the button stays usable afterwards (the add-by-name form); search results turn into "Added".
  async function add(body, btn, again) {
    btn && (btn.disabled = true);
    try {
      const r = await WP.api("POST", "/api/titles", body);
      showNom(r);
      WP.toast(r.direct ? `Added ${r.title} to the list.` : `Added ${r.title}. Thanks!`);
      if (btn && again) btn.disabled = false;
      else if (btn) { btn.textContent = "Added"; btn.classList.remove("primary"); }
      return true;
    } catch (e) {
      WP.toast(e.message);
      btn && (btn.disabled = false);
      return false;
    }
  }

  form?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const term = q.value.trim();
    if (term.length < 2) return;
    status.textContent = "Searching…";
    results.replaceChildren();
    try {
      const data = await WP.api("GET", `/api/search?q=${encodeURIComponent(term)}`);
      status.textContent = data.results.length ? `${data.results.length} results` : "No matches. Try another spelling, or add it by name below.";
      results.replaceChildren(...data.results.map((r) => {
        const btn = r.listed
          ? h("button", { type: "button", disabled: true }, LISTED[r.listed])
          : h("button", { type: "button", class: "primary" }, WP.icon("plus"), "Add");
        if (!r.listed) btn.addEventListener("click", () => add({ media_type: r.media_type, tmdb_id: r.tmdb_id }, btn));
        btn.setAttribute("aria-label", r.listed ? `${r.title}: ${LISTED[r.listed]}` : `Add ${r.title}`);
        return h("article", { class: "result" },
          r.poster ? h("img", { src: `https://image.tmdb.org/t/p/w342${r.poster}`, alt: "", loading: "lazy" })
            : h("div", { class: "ph" }, WP.icon(r.media_type === "tv" ? "tv" : "film")),
          h("div", { class: "body" },
            h("div", { class: "name" }, r.title),
            h("div", { class: "meta" },
              h("span", { class: "tag" }, r.media_type === "tv" ? "TV" : "Movie"),
              r.year ? h("span", {}, r.year) : null,
              r.in_library ? h("span", { class: "tag lib" }, "In Plex") : null),
            r.overview ? h("p", { class: "muted small", title: r.overview }, r.overview.length > 110 ? r.overview.slice(0, 108) + "…" : r.overview) : null,
            btn));
      }));
    } catch (err) {
      status.textContent = err.message;
    }
  });

  manual?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = document.getElementById("m-title");
    const ok = await add({
      media_type: document.getElementById("m-type").value,
      title: title.value.trim(),
      year: document.getElementById("m-year").value.trim() || null,
    }, manual.querySelector("button"), true);
    if (ok) { title.value = ""; document.getElementById("m-year").value = ""; title.focus(); }
  });

  function showNom(r) {
    const list = document.getElementById("noms");
    if (!list) return;
    document.getElementById("noms-empty")?.remove();
    list.hidden = false;
    list.prepend(h("li", { class: "nom" },
      WP.poster(r.poster, "", "poster", "w92"),
      h("div", {}, h("strong", {}, r.title),
        h("div", { class: "meta" }, h("span", { class: "tag" }, r.media_type === "tv" ? "TV" : "Movie"), r.year ? h("span", {}, r.year) : null,
          r.in_library ? h("span", { class: "tag lib" }, "In Plex") : null),
        h("div", { class: "meta" }, "from you")),
      // Same Remove button the page has after a reload, so a slip can be undone straight away.
      r.direct ? h("span") : h("form", { method: "post", action: `/titles/${r.id}/remove`, "data-confirm": `Remove ${r.title}?` },
        h("input", { type: "hidden", name: "csrf", value: document.querySelector('meta[name="csrf"]').content }),
        h("button", { class: "link danger", type: "submit", "aria-label": `Remove ${r.title}` }, "Remove"))));
    const n = list.children.length;
    const c = document.getElementById("noms-count");
    if (c) c.textContent = `(${n})`;
    // The admin's "Done" banner follows along: it was disabled while nothing had been suggested.
    const dn = document.getElementById("done-n");
    if (dn) dn.textContent = `${n} title${n === 1 ? "" : "s"}`;
    document.getElementById("done-btn")?.removeAttribute("disabled");
  }
})();
