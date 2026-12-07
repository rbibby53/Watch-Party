// Title page: picking a group ticks its members in "Who's watching".
"use strict";
(() => {
  const sel = document.getElementById("grp");
  if (!sel) return;
  const groups = JSON.parse(sel.dataset.groups || "[]");
  sel.addEventListener("change", () => {
    const g = groups.find((x) => String(x.id) === sel.value);
    if (!g) return;
    document.querySelectorAll('input[name="user_ids"]').forEach((cb) => { cb.checked = g.members.includes(Number(cb.value)); });
  });
})();
