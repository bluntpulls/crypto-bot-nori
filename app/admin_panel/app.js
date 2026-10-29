const $ = (id) => document.getElementById(id);
let kind = "all";
let items = [];
let timer = null;

const KIND = { tx: "сеть", ledger: "бот", check: "чек", invoice: "счёт" };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || "Ошибка");
  return data;
}

function showApp(on) {
  $("gate").classList.toggle("hidden", on);
  $("app").classList.toggle("hidden", !on);
}

function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString("ru-RU", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

function openItem(uid) {
  const item = items.find((row) => row.uid === uid);
  if (!item) return;
  $("sheetBody").innerHTML = `
    <div class="badge">${KIND[item.kind] || item.kind}</div>
    <h2>${item.title}</h2>
    <p style="color:#8ea099">${item.subtitle}</p>
    <div class="kv">
      ${item.fields.map((f) => `<div><small>${f.k}</small><b>${f.v}</b></div>`).join("")}
    </div>`;
  $("sheet").classList.remove("hidden");
}

function paint(data) {
  items = data.items || [];
  const s = data.stats || {};
  $("stats").innerHTML = [
    ["Операции", s.shown],
    ["On-chain", s.onchain],
    ["В боте", s.ledger],
    ["Чеки", s.checks],
  ]
    .map(([label, n]) => `<div class="stat"><span>${label}</span><b>${n ?? 0}</b></div>`)
    .join("");

  const people = data.people || [];
  $("people").classList.toggle("hidden", !people.length);
  $("people").innerHTML = people
    .map(
      (p) =>
        `<button type="button" class="person" data-q="${p.telegram_id}"><b>${p.username ? "@" + p.username : "id " + p.telegram_id}</b><small>${p.status} · ${p.telegram_id}</small></button>`
    )
    .join("");
  $("people").querySelectorAll(".person").forEach((btn) => {
    btn.onclick = () => {
      $("q").value = btn.dataset.q;
      load();
    };
  });

  if (!items.length) {
    $("list").innerHTML = `<div class="empty">Ничего не нашли. Попробуй @username, id, код чека или адрес.</div>`;
    return;
  }
  $("list").innerHTML = items
    .map(
      (row) => `
      <button type="button" class="row" data-uid="${row.uid}">
        <span class="badge">${KIND[row.kind] || row.kind}</span>
        <span>
          <h3>${row.title}</h3>
          <p>${row.subtitle}</p>
        </span>
        <span class="amt"><b>${row.amount} ${row.symbol}</b><span>${row.status} · ${when(row.when)}</span></span>
      </button>`
    )
    .join("");
  $("list").querySelectorAll(".row").forEach((btn) => {
    btn.onclick = () => openItem(btn.dataset.uid);
  });
}

async function load() {
  const q = $("q").value.trim();
  const data = await api(`/panel/api/feed?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(kind)}`);
  paint(data);
}

$("loginForm").onsubmit = async (e) => {
  e.preventDefault();
  $("gateErr").textContent = "";
  try {
    await api("/panel/api/login", { method: "POST", body: JSON.stringify({ token: $("token").value }) });
    showApp(true);
    await load();
  } catch (err) {
    $("gateErr").textContent = err.message;
  }
};

$("logout").onclick = async () => {
  await api("/panel/api/logout", { method: "POST", body: "{}" });
  showApp(false);
};

$("q").oninput = () => {
  clearTimeout(timer);
  timer = setTimeout(() => load().catch(() => {}), 220);
};

$("filters").onclick = (e) => {
  const btn = e.target.closest("[data-kind]");
  if (!btn) return;
  kind = btn.dataset.kind;
  document.querySelectorAll(".chip").forEach((el) => el.classList.toggle("on", el === btn));
  load().catch(() => {});
};

$("closeSheet").onclick = () => $("sheet").classList.add("hidden");
$("sheet").onclick = (e) => {
  if (e.target === $("sheet")) $("sheet").classList.add("hidden");
};
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("sheet").classList.add("hidden");
  if (e.key === "/" && document.activeElement !== $("q") && !$("app").classList.contains("hidden")) {
    e.preventDefault();
    $("q").focus();
  }
});

api("/panel/api/me")
  .then(() => {
    showApp(true);
    return load();
  })
  .catch(() => showApp(false));
