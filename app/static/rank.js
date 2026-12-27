// Rank page: one card at a time for unrated titles (keys 1-9, 0 = 10, S = skip), plus an editable list.
"use strict";
(() => {
  const items = WP.data("wp-items");
  if (!items) return;
  const { h } = WP;
  const stage = document.getElementById("stage");
  const mine = document.getElementById("mine");
  let queue = items.filter((t) => t.my_score === null).map((t) => t.id);
  const byId = new Map(items.map((t) => [t.id, t]));
  const history = [];
  let busy = false;

  async function rate(t, score) {
    if (busy) return false;
    busy = true;
    try {
      const r = await WP.api("POST", "/api/rate", { title_id: t.id, score });
      t.my_score = score;
      WP.setBadge(r.unrated);
      return true;
    } catch (e) {
      WP.toast(e.message);
      return false;
    } finally {
      busy = false;
    }
  }

  function progress() {
    const done = items.filter((t) => t.my_score !== null).length;
    document.getElementById("bar").style.width = `${Math.round((done / items.length) * 100)}%`;
    document.getElementById("count").textContent = `${done} of ${items.length} rated`;
  }

  function card(t) {
    const meta = [t.media_type === "tv" ? "TV" : "Movie", t.year, WP.runtime(t)].filter(Boolean)
      .map((bit, i) => h("span", { class: i ? "sep" : null }, bit));
    const scale = h("div", { class: "scale", role: "group", "aria-label": `Rate ${t.title} from 1 to 10` },
      Array.from({ length: 10 }, (_, i) => {
        const n = i + 1;
        return h("button", {
          type: "button", "aria-pressed": String(t.my_score === n), "aria-label": `${n}${n === 1 ? ", not for me" : n === 10 ? ", must watch" : ""}`,
          onclick: () => choose(t, n),
        }, String(n));
      }));
    return h("article", { class: "rankcard" },
      h("div", { class: "hero" },
        t.poster ? h("img", { src: `https://image.tmdb.org/t/p/w342${t.poster}`, alt: `Poster for ${t.title}` })
          : h("div", { class: "ph" }, WP.icon(t.media_type === "tv" ? "tv" : "film")),
        h("div", {},
          h("h2", {}, t.title),
          h("div", { class: "meta dots" }, meta, t.in_library ? h("span", { class: "tag lib" }, "In Plex") : null),
          t.overview ? h("p", { class: "overview" }, t.overview) : null)),
      scale,
      h("div", { class: "ends", "aria-hidden": "true" }, h("span", {}, "← not for me"), h("span", {}, "must watch →")),
      flagRow(t),
      h("div", { class: "rankfoot" },
        h("button", { type: "button", class: "link", disabled: !history.length, onclick: undo }, "← Back"),
        h("span", { class: "muted small" }, `${queue.length} left`),
        h("button", { type: "button", class: "link", onclick: skip }, "Skip for now")));
  }

  function flagRow(t) {
    const mk = (flag, label) => h("button", {
      type: "button", class: "flagbtn", "aria-pressed": String(t.my_flag === flag),
      onclick: async (e) => {
        const btn = e.currentTarget;
        const next = t.my_flag === flag ? null : flag;
        try {
          await WP.api("POST", "/api/flag", { title_id: t.id, flag: next });
          t.my_flag = next;
          btn.parentElement.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", "false"));
          if (next) btn.setAttribute("aria-pressed", "true");
          WP.toast(next === "need" ? "They'll wait for you." : next === "skip" ? "They can go ahead without you." : "Cleared.");
        } catch (err) { WP.toast(err.message); }
      },
    }, label);
    return h("div", { class: "rankflags", role: "group", "aria-label": "If you can't be there" },
      h("span", {}, "If you can't be there:"), mk("need", "Wait for me"), mk("skip", "Go ahead without me"));
  }

  function show() {
    // Keep the keyboard in the card after a rating, Skip or Back. Not on arrival: a focus ring on "1" before anyone
    // has touched the page reads as a rating already chosen. The number keys work without focus either way.
    const wasInside = stage.contains(document.activeElement);
    progress();
    if (!queue.length) {
      stage.replaceChildren(h("div", { class: "empty card" },
        WP.icon("check"),
        h("h2", {}, "All rated. Thank you!"),
        h("p", { class: "muted" }, "The dashboard now knows what you'd like to watch."),
        h("a", { class: "btn primary", href: "/" }, "See what's up next")));
      if (wasInside) stage.querySelector("a")?.focus({ preventScroll: true });
    } else {
      stage.replaceChildren(card(byId.get(queue[0])));
      if (wasInside) stage.querySelector(".scale button")?.focus({ preventScroll: true });
    }
    renderMine();
  }

  async function choose(t, n) {
    if (await rate(t, n)) {
      history.push(t.id);
      queue = queue.filter((id) => id !== t.id);
      show();
    }
  }

  function skip() {
    if (queue.length > 1) queue.push(queue.shift());
    else WP.toast("That's the last one.");
    show();
  }

  function undo() {
    const id = history.pop();
    if (id === undefined) return;
    queue = [id, ...queue.filter((x) => x !== id)];
    show();
  }

  function renderMine() {
    const rated = items.filter((t) => t.my_score !== null).sort((a, b) => b.my_score - a.my_score || a.title.localeCompare(b.title));
    mine.replaceChildren(...rated.map((t) => {
      const sel = h("select", { "aria-label": `Your rating for ${t.title}` },
        Array.from({ length: 10 }, (_, i) => h("option", { value: String(10 - i), selected: t.my_score === 10 - i }, String(10 - i))));
      sel.addEventListener("change", async () => {
        const ok = await rate(t, Number(sel.value));
        if (ok) { WP.toast(`${t.title}: ${sel.value}/10`); progress(); } else sel.value = String(t.my_score);
      });
      return h("li", {}, WP.posterLink(t, "w92"),
        h("div", {}, h("a", { href: `/t/${t.id}` }, t.title), h("div", { class: "meta" }, t.media_type === "tv" ? "TV" : "Movie", t.year ? ` · ${t.year}` : "")),
        sel);
    }));
  }

  document.addEventListener("keydown", (e) => {
    if (!queue.length || e.target.closest("select, input, textarea") || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = byId.get(queue[0]);
    if (/^[0-9]$/.test(e.key)) { e.preventDefault(); choose(t, e.key === "0" ? 10 : Number(e.key)); }
    else if (e.key.toLowerCase() === "s") skip();
  });

  show();
})();
