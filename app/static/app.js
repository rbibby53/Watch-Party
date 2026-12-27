// Shared helpers: JSON calls with the CSRF token, a toast, element builder, and avatars.
"use strict";

const WP = (() => {
  const csrf = () => document.querySelector('meta[name="csrf"]').content;

  async function api(method, url, body) {
    const opts = { method, headers: { "Accept": "application/json", "X-CSRF-Token": csrf() } };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(url, opts);
    } catch (e) {
      throw new Error("Couldn't reach the server. Check your connection.");
    }
    let data = {};
    try { data = await res.json(); } catch (e) { /* not JSON */ }
    if (!res.ok) {
      const detail = data.error || data.detail;
      throw new Error(typeof detail === "string" ? detail : `Something went wrong (${res.status}).`);
    }
    return data;
  }

  let toastTimer;
  function toast(msg) {
    const t = document.getElementById("toast");
    if (!t) return;
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 3200);
  }

  // h("div", {class: "x", onclick: fn}, child, "text", ...)
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  function icon(name, cls) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("aria-hidden", "true");
    if (cls) svg.setAttribute("class", cls);
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", `/static/icons.svg#${name}`);
    svg.append(use);
    return svg;
  }

  function avatar(m, small) {
    // Gravatar on top of the initials (transparent when the person has none).
    return h("span", { class: `avatar ${m.color}${small ? " sm" : ""}`, title: m.name, "aria-hidden": "true" }, m.initials,
      m.avatar ? h("img", { src: m.avatar, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }) : null);
  }

  // A poster that opens the title too (a bigger thing to tap). The title link beside it is the one that's announced.
  function posterLink(t, size) {
    return h("a", { class: "posterlink", href: `/t/${t.id}`, tabindex: "-1", "aria-hidden": "true" }, poster(t.poster, "", "poster", size));
  }

  function poster(path, alt, cls = "poster", size = "w185") {
    if (!path) return h("div", { class: `${cls} ph`, role: "img", "aria-label": alt || "No poster" }, icon("film"));
    return h("img", { class: cls, src: `https://image.tmdb.org/t/p/${size}${path}`, alt: alt || "", loading: "lazy" });
  }

  function runtime(t) {
    if (t.media_type === "tv") return t.seasons ? `${t.seasons} season${t.seasons === 1 ? "" : "s"}` : "";
    if (!t.runtime) return "";
    const hh = Math.floor(t.runtime / 60), mm = t.runtime % 60;
    return hh ? `${hh}h ${mm}m` : `${mm}m`;
  }

  function setBadge(n) {
    const b = document.getElementById("unrated-badge");
    if (b) {
      b.textContent = n;
      b.setAttribute("aria-label", `${n} to rank`);
      b.hidden = n === 0;
    }
  }

  function data(id) {
    const el = document.getElementById(id);
    return el ? JSON.parse(el.textContent) : null;
  }

  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
  };

  return { api, toast, h, icon, avatar, poster, posterLink, runtime, setBadge, data, store };
})();

// Confirm buttons: <button data-confirm="Sure?">
document.addEventListener("submit", (e) => {
  const btn = e.submitter;
  const msg = (btn && btn.dataset.confirm) || e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
});
// A picture that didn't load (Gravatar blocked or offline) is taken away, so the initials under it show
// instead of a broken-image mark. Errors don't bubble, hence the capture; images that failed before this
// script ran are swept once.
function dropBroken(img) { if (img.closest(".avatar")) img.remove(); }
document.addEventListener("error", (e) => { if (e.target instanceof HTMLImageElement) dropBroken(e.target); }, true);
document.querySelectorAll(".avatar img").forEach((img) => { if (img.complete && !img.naturalWidth) dropBroken(img); });
// Error pages: "Go back and fix it" returns to the form as it was filled in.
document.querySelectorAll("[data-back]").forEach((b) => {
  if (history.length > 1) { b.hidden = false; b.addEventListener("click", () => history.back()); }
});
// Auto-submit selects: <select data-autosubmit>
document.addEventListener("change", (e) => {
  if (e.target.matches("select[data-autosubmit]")) e.target.form.requestSubmit();
});
