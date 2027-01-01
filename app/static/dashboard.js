// Dashboard: pick who's present, then rank every listed title for that group.
"use strict";
(() => {
  const D = WP.data("wp-data");
  if (!D) return;
  const { h } = WP;
  const byId = new Map(D.members.map((m) => [m.id, m]));
  // Missing ratings are GUESSED, not set to a fixed number (Ryan, 2026-12-07): start from how everyone who rated the
  // title scored it, then adjust for how generous this person usually is (their average minus everyone's average).
  // A classic baseline predictor; it needs no extra data and is easy to explain. Guesses show as "~7".
  const clamp = (v) => Math.min(10, Math.max(1, v));
  const avg = (xs) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
  const allScores = D.titles.flatMap((t) => Object.values(t.ratings));
  const globalMean = avg(allScores);
  const personBias = new Map(D.members.map((m) => {
    const mine = D.titles.map((t) => t.ratings[m.id]).filter((v) => v !== undefined);
    // Few ratings = weak evidence: shrink the bias toward 0 (full strength from ~5 ratings).
    const b = mine.length && globalMean !== null ? (avg(mine) - globalMean) * (mine.length / (mine.length + 3)) : 0;
    return [m.id, b];
  }));
  function guess(t, id) {
    const tm = avg(Object.values(t.ratings));
    if (tm === null) return null; // nobody has rated it: nothing to go on
    return clamp(tm + (personBias.get(id) || 0));
  }

  // Who's here: remembered per device. Default: everyone.
  let present = new Set((WP.store.get("wp.present", null) || D.members.map((m) => m.id)).filter((id) => byId.has(id)));
  if (!present.size) present = new Set(D.members.map((m) => m.id));
  let type = WP.store.get("wp.type", "all");
  let sort = WP.store.get("wp.sort", "group");
  let libOnly = WP.store.get("wp.lib", false);

  const $ = (id) => document.getElementById(id);

  function score(t) {
    const ids = [...present];
    const given = ids.filter((id) => t.ratings[id] !== undefined).map((id) => t.ratings[id]);
    const filled = ids.map((id) => (t.ratings[id] !== undefined ? t.ratings[id] : guess(t, id))).filter((v) => v !== null);
    const mean = filled.length ? avg(filled) : null;
    return {
      mean,
      min: filled.length ? Math.min(...filled) : null,
      hype: given.filter((s) => s >= 8).length,
      missing: ids.filter((id) => t.ratings[id] === undefined),
      rated: given.length,
    };
  }

  const n = (v) => (v === null ? -1 : v); // unscored titles sort last
  const SORTS = {
    group: (a, b) => n(b.s.mean) - n(a.s.mean) || n(b.s.min) - n(a.s.min),
    safe: (a, b) => n(b.s.min) - n(a.s.min) || n(b.s.mean) - n(a.s.mean),
    hype: (a, b) => b.s.hype - a.s.hype || n(b.s.mean) - n(a.s.mean),
  };
  const EXPLAIN = {
    group: "Average rating of the people watching. If someone hasn't rated a title yet, their score is a guess (~) from how the others rated it and how generous they usually are.",
    safe: "Titles where the least-excited person is happiest come first, so nobody sits through something they hate.",
    hype: "Titles with the most 8s, 9s and 10s from the people watching come first.",
  };

  const groups = D.groups || [];
  const sameSet = (ids) => ids.length === present.size && ids.every((id) => present.has(id));
  const currentGroup = () => groups.find((g) => sameSet(g.members));

  function renderGroups() {
    const box = $("groups");
    if (!box) return;
    box.hidden = !groups.length;
    box.replaceChildren(...groups.map((g) => h("button", {
      type: "button", class: "groupbtn", "aria-pressed": String(sameSet(g.members)),
      title: g.members.map((id) => byId.get(id)?.name).filter(Boolean).join(", "),
      onclick: () => { present = new Set(g.members); save(); render(); },
    }, g.name)));
  }

  function renderWho() {
    const box = $("who");
    if (!box) return;
    box.replaceChildren(...D.members.map((m) =>
      h("button", {
        type: "button", class: "chip", "aria-pressed": String(present.has(m.id)),
        onclick: () => {
          if (present.has(m.id)) { if (present.size > 1) present.delete(m.id); else return WP.toast("Someone has to be watching."); }
          else present.add(m.id);
          save(); render();
        },
      }, WP.avatar(m), m.id === D.me ? `${m.name} (you)` : m.name)));
  }

  // The one-line summary phones show in place of the group and people chips.
  function renderSummary() {
    const btn = $("who-sum");
    if (!btn) return;
    const g = currentGroup(), here = D.members.filter((m) => present.has(m.id));
    const label = g ? g.name
      : here.length === D.members.length ? "Everyone"
      : here.length === 1 ? (here[0].id === D.me ? "Just me" : here[0].name)
      : here.length === 2 ? here.map((m) => m.name.split(" ")[0]).join(" and ")
      : `${here[0].name.split(" ")[0]}, ${here[1].name.split(" ")[0]} and ${here.length - 2} more`;
    btn.replaceChildren(h("span", { class: "whosum-k" }, "Watching"), h("span", { class: "whosum-v" }, label),
      h("span", { class: "whosum-c", "aria-hidden": "true" }, btn.getAttribute("aria-expanded") === "true" ? "Done" : "Change"));
  }

  function save() {
    WP.store.set("wp.present", [...present]);
    WP.store.set("wp.type", type);
    WP.store.set("wp.sort", sort);
    WP.store.set("wp.lib", libOnly);
  }

  // Screen readers get the name with each score; sighted people get it from the picture.
  const who = (m, note) => h("span", { class: "vh" }, `${m.name}${note ? `, ${note}` : ""}: `);

  function pills(t) {
    return h("div", { class: "scores" }, [...present].map((id) => {
      const m = byId.get(id);
      const v = t.ratings[id];
      if (v === undefined) {
        const g = guess(t, id);
        if (g === null) return h("span", { class: "pill missing", title: `${m.name} hasn't rated this` }, WP.avatar(m), who(m, "not rated"), h("span", { "aria-hidden": "true" }, "–"));
        return h("span", { class: "pill guess", title: `${m.name} hasn't rated this yet. Best guess: about ${Math.round(g)}` }, WP.avatar(m), who(m, "a guess of about"), `~${Math.round(g)}`);
      }
      return h("span", { class: `pill${v <= 3 ? " low" : ""}`, title: `${m.name}: ${v}/10` }, WP.avatar(m), who(m), String(v));
    }));
  }

  function meta(t) {
    const bits = [h("span", { class: "tag" }, t.media_type === "tv" ? "TV" : "Movie")];
    if (t.year) bits.push(h("span", {}, t.year));
    const rt = WP.runtime(t);
    if (rt) bits.push(h("span", { class: "sep" }, rt));
    if (t.in_library) bits.push(h("span", { class: "tag lib" }, "In Plex"));
    return h("div", { class: "meta dots" }, bits);
  }

  function renderNow() {
    const now = D.titles.filter((t) => t.status === "watching");
    $("now-section").hidden = !now.length;
    $("now").replaceChildren(...now.map((t) => h("article", { class: "nowcard" },
      WP.posterLink(t),
      h("div", {},
        h("div", { class: "live" }, "Watching", t.group_id && groups.find((g) => g.id === t.group_id) ? ` · ${groups.find((g) => g.id === t.group_id).name}` : ""),
        h("h3", {}, h("a", { href: `/t/${t.id}` }, t.title)),
        t.progress ? h("div", { class: "meta" }, `Up to ${t.progress}`) : null,
        h("div", { class: "faces", role: "img", "aria-label": "Watching: " + t.watchers.map((id) => byId.get(id)?.name).filter(Boolean).join(", ") },
          t.watchers.filter((id) => byId.has(id)).map((id) => WP.avatar(byId.get(id), true))),
      ))));
  }

  function render() {
    renderGroups();
    renderWho();
    renderSummary();
    renderNow();
    const list = $("list");
    if (!list) return;
    document.querySelectorAll("#type button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.v === type)));
    $("sort").value = sort;
    $("lib").checked = libOnly;
    $("explain").textContent = EXPLAIN[sort];

    const rows = D.titles
      .filter((t) => t.status === "listed")
      .filter((t) => type === "all" || t.media_type === type)
      .filter((t) => !libOnly || t.in_library)
      .map((t) => ({ t, s: score(t) }))
      .sort((a, b) => SORTS[sort](a, b) || a.t.title.localeCompare(b.t.title));

    // "Wait for me": titles flagged by someone who is not here move to their own section.
    const waitingFor = (t) => Object.entries(t.flags || {})
      .filter(([id, f]) => f === "need" && !present.has(Number(id)) && byId.has(Number(id))).map(([id]) => byId.get(Number(id)));
    const goAhead = (t) => Object.entries(t.flags || {})
      .filter(([id, f]) => f === "skip" && !present.has(Number(id)) && byId.has(Number(id))).map(([id]) => byId.get(Number(id)));
    const names = (ms) => ms.map((m) => m.name.split(" ")[0]).join(", ");
    const waiting = rows.filter((r) => waitingFor(r.t).length);
    const ready = rows.filter((r) => !waitingFor(r.t).length);

    const cg = currentGroup();
    const withIds = [...present].join(",") + (cg ? `&group=${cg.id}` : "");
    list.replaceChildren(...ready.map(({ t, s }, i) => {
      const note = s.mean === null ? "no ratings yet" : s.missing.length
        ? `${s.missing.length} guessed`
        : sort === "hype" ? `${s.hype} excited` : sort === "safe" ? `lowest ${Number.isInteger(s.min) ? s.min : "~" + Math.round(s.min)}` : "group score";
      return h("li", { class: "item" },
        h("span", { class: "pos" }, String(i + 1)),
        WP.posterLink(t),
        h("div", {},
          h("h3", {}, h("a", { href: `/t/${t.id}` }, t.title)),
          meta(t),
          goAhead(t).length ? h("div", { class: "flags" }, h("span", { class: "flagtag skip" }, `${names(goAhead(t))}: go ahead without me`)) : null,
          pills(t)),
        h("div", { class: "big" },
          s.mean === null ? h("b", { "aria-label": "Not rated yet" }, "–") : h("b", { "aria-label": `Group score ${s.mean.toFixed(1)} out of 10${s.missing.length ? ", partly guessed" : ""}` }, (s.missing.length ? "~" : "") + s.mean.toFixed(1)),
          h("span", {}, note),
          h("div", { class: "go" }, h("a", { class: "btn", href: `/t/${t.id}?with=${withIds}`, "aria-label": `Watch ${t.title}` },
            WP.icon("play"), "Watch"))));
    }));
    $("none").hidden = ready.length > 0;
    const ws = $("waiting-section");
    if (ws) {
      ws.hidden = !waiting.length;
      $("waiting").replaceChildren(...waiting.map(({ t, s }) => h("li", { class: "item" },
        h("span", { class: "pos" }, ""),
        WP.posterLink(t),
        h("div", {},
          h("h3", {}, h("a", { href: `/t/${t.id}` }, t.title)),
          meta(t),
          h("div", { class: "flags" }, h("span", { class: "flagtag need" }, `Waiting for ${names(waitingFor(t))}`))),
        h("div", { class: "big" }, h("b", {}, s.mean === null ? "–" : s.mean.toFixed(1)), h("span", {}, "group score")))));
    }
  }

  document.querySelectorAll("#type button").forEach((b) => b.addEventListener("click", () => { type = b.dataset.v; save(); render(); }));
  $("sort")?.addEventListener("change", (e) => { sort = e.target.value; save(); render(); });
  $("lib")?.addEventListener("change", (e) => { libOnly = e.target.checked; save(); render(); });
  $("who-sum")?.addEventListener("click", (e) => {
    const btn = e.currentTarget, open = btn.getAttribute("aria-expanded") !== "true";
    btn.setAttribute("aria-expanded", String(open));
    $("who-fold").classList.toggle("is-open", open);
    renderSummary();
  });
  // "Help us pick" (only on the page when the server has it set up): Claude chooses up to three titles for the
  // people picked above, within the Type and "In Plex now" filters. The ranked list below is untouched.
  function hidePicks() { const o = $("ask-out"); if (o) o.hidden = true; }
  $("ask-clear")?.addEventListener("click", hidePicks);
  $("ask-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("ask-go");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "Thinking…";
    try {
      const r = await WP.api("POST", "/api/suggest", { present: [...present], media_type: type, library_only: libOnly, mood: $("ask-mood").value });
      const cg = currentGroup();
      const withIds = [...present].join(",") + (cg ? `&group=${cg.id}` : "");
      const byTitle = new Map(D.titles.map((t) => [t.id, t]));
      $("ask-note").textContent = r.note || "";
      $("ask-note").hidden = !r.note;
      $("ask-list").replaceChildren(...r.picks.filter((p) => byTitle.has(p.id)).map((p, i) => {
        const t = byTitle.get(p.id);
        return h("li", { class: "item" },
          h("span", { class: "pos" }, String(i + 1)),
          WP.posterLink(t),
          h("div", {}, h("h3", {}, h("a", { href: `/t/${t.id}` }, t.title)), meta(t), h("p", { class: "why" }, p.reason), pills(t)),
          h("div", { class: "big" }, h("div", { class: "go" }, h("a", { class: "btn", href: `/t/${t.id}?with=${withIds}`, "aria-label": `Watch ${t.title}` },
            WP.icon("play"), "Watch"))));
      }));
      $("ask-out").hidden = false;
    } catch (err) {
      WP.toast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Help us pick";
    }
  });

  $("who-all")?.addEventListener("click", () => { present = new Set(D.members.map((m) => m.id)); save(); render(); });
  $("who-me")?.addEventListener("click", () => { present = new Set([D.me]); save(); render(); });
  render();
})();
