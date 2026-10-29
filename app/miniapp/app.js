const tg = window.Telegram?.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
  try {
    // Lock NoriX mint chrome — ignore Telegram blue/light theme bleed
    tg.setHeaderColor("#060a0c");
    tg.setBackgroundColor("#060a0c");
    tg.setBottomBarColor?.("#060a0c");
    tg.enableClosingConfirmation?.(false);
    document.documentElement.style.colorScheme = "dark";
    document.body.style.background = "#060a0c";
  } catch (_) {}
}

const state = {
  hide: false,
  hideZero: true,
  total: 0,
  rows: [],
  assetNetworks: {},
  evm: "",
  sol: "",
  addresses: {},
  recvSymbol: "USDT",
  recvNetwork: "solana",
  sendMode: "user", // user | wallet
  sendSymbol: "USDT",
  sendNetwork: "solana",
  checks: [],
  history: [],
  view: "home",
  _mbHandler: null,
};

const NET_LABEL = {
  solana: "Solana",
  ethereum: "Ethereum",
  bsc: "BNB Smart Chain",
  polygon: "Polygon",
  arbitrum: "Arbitrum One",
  base: "Base",
};

const DEFAULT_NET = {
  USDT: "solana",
  USDC: "solana",
  SOL: "solana",
  ETH: "ethereum",
  BNB: "bsc",
  POL: "polygon",
  MATIC: "polygon",
};

const $ = (id) => document.getElementById(id);

const ASSET_CLASS = {
  USDT: "usdt",
  USDC: "usdc",
  SOL: "sol",
  ETH: "eth",
  BNB: "bnb",
};

function money(v) {
  return Number(v || 0).toLocaleString("ru-RU", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

function fmtAmt(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v || "0");
  if (n === 0) return "0";
  if (Math.abs(n) >= 1000) return n.toLocaleString("ru-RU", { maximumFractionDigits: 2 });
  if (Math.abs(n) >= 1) return n.toLocaleString("ru-RU", { maximumFractionDigits: 4 });
  return n.toLocaleString("ru-RU", { maximumFractionDigits: 6 });
}

function headers(json = false) {
  const h = { "X-Telegram-Init-Data": tg?.initData || "" };
  if (json) h["Content-Type"] = "application/json";
  return h;
}

function haptic(type = "light") {
  try {
    if (type === "success") tg?.HapticFeedback?.notificationOccurred?.("success");
    else if (type === "error") tg?.HapticFeedback?.notificationOccurred?.("error");
    else tg?.HapticFeedback?.impactOccurred?.(type);
  } catch (_) {}
}

function toast(msg, ms = 2200) {
  const el = $("toast");
  if (!el) {
    if (tg?.showAlert) tg.showAlert(String(msg));
    else alert(String(msg));
    return;
  }
  el.textContent = String(msg);
  el.classList.remove("hidden");
  requestAnimationFrame(() => el.classList.add("show"));
  clearTimeout(state._toastTimer);
  state._toastTimer = setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.classList.add("hidden"), 250);
  }, ms);
}

function usdtBalance() {
  const row = state.rows.find(
    (r) => r.symbol === "USDT" && String(r.network_key || "").includes("sol")
  ) || state.rows.find((r) => r.symbol === "USDT");
  return Number(row?.amount || 0);
}

function go(name) {
  state.view = name;
  document.querySelectorAll(".view").forEach((el) => el.classList.add("hidden"));
  const view = document.getElementById(`view-${name}`);
  if (view) view.classList.remove("hidden");

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.classList.toggle("active", tab.dataset.go === name);
  });

  if (name === "checks") loadChecks();
  if (name === "receive") paintRecvAssets();
  if (name === "send") paintSendForm();
  if (name === "activity") loadHistory();
  setMainButton(name);
  haptic("light");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setMainButton(view) {
  const mb = tg?.MainButton;
  if (!mb) return;
  if (state._mbHandler) {
    try {
      mb.offClick(state._mbHandler);
    } catch (_) {}
  }
  let handler = null;
  let text = "";
  if (view === "home") {
    text = "Получить";
    handler = () => go("receive");
  } else if (view === "receive") {
    text = "Скопировать адрес";
    handler = () => copyAddr();
  } else if (view === "send") {
    text = "Отправить";
    handler = () => doSend();
  } else if (view === "checks") {
    text = "Создать чек";
    handler = () => doCreateCheck();
  } else {
    mb.hide();
    state._mbHandler = null;
    return;
  }
  state._mbHandler = handler;
  mb.setParams?.({
    text,
    color: "#2eb87a",
    text_color: "#06140f",
    is_active: true,
    is_visible: true,
  });
  try {
    mb.setText(text);
    mb.setParams?.({ color: "#2eb87a", text_color: "#06140f" });
  } catch (_) {
    mb.setText(text);
  }
  mb.onClick(handler);
  mb.show();
}

function paintBalance() {
  $("total").textContent = state.hide ? "••••••" : `$${money(state.total)}`;
}

function paintAssets() {
  const rows = state.rows.filter((b) => !state.hideZero || Number(b.amount) > 0);
  const box = $("assets");
  if (!rows.length) {
    box.innerHTML = `<div class="empty">Кошелёк пуст.<br/>Нажми «Получить» — USDT на Solana за секунду.</div>`;
    return;
  }
  box.innerHTML = rows
    .map((b) => {
      const cls = ASSET_CLASS[b.symbol] || "default";
      const letter = (b.symbol || "?")[0];
      return `<button type="button" class="asset-btn" data-sym="${b.symbol}">
        <div class="asset-left">
          <div class="badge ${cls}">${letter}</div>
          <div>
            <div class="sym">${b.symbol}</div>
            <div class="net">${b.network}</div>
          </div>
        </div>
        <div class="right">
          <div>${state.hide ? "••••" : fmtAmt(b.amount)}</div>
          <div class="usd">${!state.hide && b.usd != null ? "$" + money(b.usd) : ""}</div>
        </div>
      </button>`;
    })
    .join("");
  box.querySelectorAll("[data-sym]").forEach((el) => {
    el.onclick = () => {
      state.recvSymbol = el.dataset.sym;
      go("receive");
    };
  });
}

function networksForSymbol(sym) {
  const key = String(sym || "").toUpperCase();
  const catalog = state.assetNetworks?.[key];
  if (Array.isArray(catalog) && catalog.length) {
    return catalog.map((n) => ({
      network_key: n.network_key,
      network: n.network || NET_LABEL[n.network_key] || n.network_key,
    }));
  }
  const rows = state.rows.filter((r) => String(r.symbol || "").toUpperCase() === key);
  if (rows.length) {
    const seen = new Map();
    for (const r of rows) {
      if (!seen.has(r.network_key)) {
        seen.set(r.network_key, {
          network_key: r.network_key,
          network: r.network || NET_LABEL[r.network_key] || r.network_key,
        });
      }
    }
    return [...seen.values()].sort((a, b) =>
      a.network_key === "solana" ? -1 : b.network_key === "solana" ? 1 : 0
    );
  }
  const fallback = DEFAULT_NET[key] || "ethereum";
  return [{ network_key: fallback, network: NET_LABEL[fallback] || fallback }];
}

function pickDefaultNetwork(sym, nets) {
  const preferred = DEFAULT_NET[String(sym || "").toUpperCase()];
  if (preferred && nets.find((n) => n.network_key === preferred)) return preferred;
  return nets[0]?.network_key || preferred || "solana";
}

function shortAddr(addr) {
  const a = String(addr || "").trim();
  if (!a) return "";
  if (a.length <= 18) return a;
  return `${a.slice(0, 8)}…${a.slice(-6)}`;
}

function availableSymbols() {
  const preferred = ["USDT", "USDC", "SOL", "ETH", "BNB", "POL"];
  const fromCatalog = Object.keys(state.assetNetworks || {});
  const fromRows = state.rows.map((r) => r.symbol);
  const symbols = [...new Set([...fromCatalog, ...fromRows, ...preferred].filter(Boolean))];
  symbols.sort((a, b) => {
    const ia = preferred.indexOf(a);
    const ib = preferred.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  });
  return symbols;
}

function addressForNetwork(key) {
  if (!key) return "";
  if (state.addresses && state.addresses[key]) return state.addresses[key];
  if (key === "solana") return state.sol || "";
  return state.evm || "";
}

function paintRecvNets() {
  const nets = networksForSymbol(state.recvSymbol);
  if (!nets.find((n) => n.network_key === state.recvNetwork)) {
    state.recvNetwork = pickDefaultNetwork(state.recvSymbol, nets);
  }
  const section = $("recvNetSection");
  const box = $("recvNets");
  if (!box) return;
  if (section) section.classList.toggle("hidden", !nets.length);
  box.innerHTML = nets
    .map(
      (n) =>
        `<button type="button" class="chip${n.network_key === state.recvNetwork ? " active" : ""}" data-net="${n.network_key}">${n.network}</button>`
    )
    .join("");
  box.querySelectorAll("[data-net]").forEach((btn) => {
    btn.onclick = () => {
      state.recvNetwork = btn.dataset.net;
      paintRecvNets();
      showReceive();
      haptic("light");
    };
  });
}

function paintRecvAssets() {
  const symbols = availableSymbols();
  if (!symbols.includes(state.recvSymbol)) state.recvSymbol = symbols[0] || "USDT";
  $("recvAssets").innerHTML = symbols
    .map(
      (s) =>
        `<button type="button" class="chip${s === state.recvSymbol ? " active" : ""}" data-sym="${s}">${s}</button>`
    )
    .join("");
  $("recvAssets").querySelectorAll(".chip").forEach((btn) => {
    btn.onclick = () => {
      state.recvSymbol = btn.dataset.sym;
      const nets = networksForSymbol(state.recvSymbol);
      state.recvNetwork = pickDefaultNetwork(state.recvSymbol, nets);
      paintRecvAssets();
      haptic("light");
    };
  });
  showReceive();
}

function showReceive() {
  const sym = state.recvSymbol;
  const nets = networksForSymbol(sym);
  if (!nets.find((n) => n.network_key === state.recvNetwork)) {
    state.recvNetwork = pickDefaultNetwork(sym, nets);
  }
  paintRecvNets();
  const netInfo = nets.find((n) => n.network_key === state.recvNetwork) || nets[0];
  const netKey = netInfo?.network_key || state.recvNetwork;
  const netName = netInfo?.network || NET_LABEL[netKey] || netKey;
  const addr = addressForNetwork(netKey);

  $("recvMeta").textContent = `${sym} · ${netName}`;
  const addrEl = $("recvAddr");
  if (addrEl) {
    if (addr) {
      addrEl.dataset.full = addr;
      addrEl.textContent = shortAddr(addr);
      addrEl.title = addr;
    } else {
      addrEl.dataset.full = "";
      addrEl.textContent = "Адрес ещё не создан — открой /start в боте";
      addrEl.removeAttribute("title");
    }
  }
  $("recvResult").classList.remove("hidden");

  const warn = $("recvWarn");
  if (warn) {
    warn.textContent = addr
      ? `Отправляй только ${sym} в сети ${netName}. Другая сеть — потеря средств.`
      : "Адрес для этой сети не найден. Нажми /start в боте и обнови Mini App.";
  }

  const img = $("recvQrImg");
  if (img) {
    if (addr) {
      img.src = `/miniapp/api/qr.png?data=${encodeURIComponent(addr)}&t=${Date.now()}`;
      img.classList.remove("hidden");
      img.alt = `QR ${sym}`;
    } else {
      img.removeAttribute("src");
      img.classList.add("hidden");
      img.alt = "";
    }
  }
}

function botUsername() {
  return window.__NORIX_BOT__ || "asdsadadsdasdsdbot";
}

function botDeepLink(code) {
  return `https://t.me/${botUsername()}?start=check_${code}`;
}

async function shareCheck(code, amount, symbol) {
  const link = botDeepLink(code);
  const text = `✦ Тебе чек NoriX на ${amount} ${symbol}`;
  // CryptoBot: open inline gift-card picker in any chat
  if (typeof tg?.switchInlineQuery === "function") {
    try {
      tg.switchInlineQuery(`check_${code}`);
      return;
    } catch (_) {}
  }
  if (tg?.openTelegramLink) {
    tg.openTelegramLink(
      `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`
    );
    return;
  }
  try {
    await navigator.clipboard.writeText(link);
    toast("Ссылка скопирована");
  } catch (_) {
    toast(link);
  }
}

async function loadWallet() {
  $("subtitle").textContent = "синхронизация…";
  $("pillLive").textContent = "…";
  try {
    const res = await fetch("/miniapp/api/wallet", { headers: headers() });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    const data = await res.json();
    state.total = Number(data.total_usd || 0);
    state.evm = data.address || "";
    state.sol = data.sol_address || "";
    state.addresses = data.addresses || {};
    if (state.evm && !state.addresses.ethereum) state.addresses.ethereum = state.evm;
    if (state.sol && !state.addresses.solana) state.addresses.solana = state.sol;
    state.rows = data.balances || [];
    state.assetNetworks = data.asset_networks || {};
    if (data.bot_username) window.__NORIX_BOT__ = data.bot_username;
    const live = state.rows.filter((b) => Number(b.amount) > 0).length;
    $("subtitle").textContent = live
      ? `${live} актив${live === 1 ? "" : live < 5 ? "а" : "ов"} на балансе`
      : "баланс пуст — получи USDT";
    $("pillLive").textContent = live ? `${live} live` : "пусто";
    const u = data.user || tg?.initDataUnsafe?.user;
    if (u) {
      $("userHint").textContent = u.username
        ? `@${u.username}`
        : u.first_name || "кошелёк";
    }
    paintBalance();
    paintAssets();
  } catch (e) {
    $("subtitle").textContent = "открой из Telegram-бота";
    $("pillLive").textContent = "offline";
    $("assets").innerHTML = `<div class="empty">Не удалось авторизоваться.<br/>Запусти Mini App кнопкой в NoriX.</div>`;
    console.error(e);
  }
}

async function loadChecks() {
  const box = $("checksList");
  box.innerHTML = `<div class="skeleton"></div><div class="skeleton"></div>`;
  try {
    const res = await fetch("/miniapp/api/checks", { headers: headers() });
    if (!res.ok) throw new Error("fail");
    const data = await res.json();
    state.checks = data.checks || [];
    if (!state.checks.length) {
      box.innerHTML = `<div class="empty">Пока нет чеков.<br/>Создай первый выше — и кинь в любой чат.</div>`;
      return;
    }
    box.innerHTML = state.checks
      .map((c) => {
        const active = c.status === "active";
        return `<div class="check">
          <div class="check-row">
            <div>
              <div class="sym">${fmtAmt(c.amount)} ${c.symbol}</div>
              <div class="code">${c.code}</div>
            </div>
            <div class="right">
              <div class="${active ? "status-active" : "status-other"}">${c.status}</div>
              <div class="meta">${c.activations_used}/${c.max_activations}</div>
            </div>
          </div>
          ${
            active
              ? `<div class="check-actions">
            <button type="button" data-share="${c.code}" data-amt="${c.amount}" data-sym="${c.symbol}">Отправить</button>
            <button type="button" data-copy="${c.code}">Ссылка</button>
            <button type="button" class="danger" data-cancel="${c.code}">Отмена</button>
          </div>`
              : ""
          }
        </div>`;
      })
      .join("");
    box.querySelectorAll("[data-share]").forEach((btn) => {
      btn.onclick = () => shareCheck(btn.dataset.share, btn.dataset.amt, btn.dataset.sym);
    });
    box.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.onclick = async () => {
        const link = botDeepLink(btn.dataset.copy);
        try {
          await navigator.clipboard.writeText(link);
          haptic("success");
          toast("Ссылка скопирована");
        } catch (_) {
          toast(link);
        }
      };
    });
    box.querySelectorAll("[data-cancel]").forEach((btn) => {
      btn.onclick = () => cancelCheck(btn.dataset.cancel);
    });
  } catch (_) {
    box.innerHTML = `<div class="empty">Не удалось загрузить чеки.</div>`;
  }
}

async function loadHistory() {
  const box = $("historyList");
  box.innerHTML = `<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>`;
  try {
    const res = await fetch("/miniapp/api/history", { headers: headers() });
    if (!res.ok) throw new Error("fail");
    const data = await res.json();
    state.history = data.items || [];
    if (!state.history.length) {
      box.innerHTML = `<div class="empty">Пока пусто.<br/>Получи, отправь или создай чек — появится здесь.</div>`;
      return;
    }
    box.innerHTML = state.history
      .map((item) => {
        const isIn =
          item.direction === "deposit" ||
          item.direction === "in" ||
          item.direction === "DEPOSIT";
        const when = item.at
          ? new Date(item.at).toLocaleString("ru-RU", {
              day: "2-digit",
              month: "short",
              hour: "2-digit",
              minute: "2-digit",
            })
          : "";
        const title =
          item.kind === "ledger"
            ? item.status === "check_claim"
              ? "Чек"
              : "Перевод"
            : isIn
              ? "Пополнение"
              : "Вывод";
        return `<div class="hist-item">
          <div class="hist-left">
            <div class="dir ${isIn ? "in" : "out"}">${isIn ? "↓" : "↑"}</div>
            <div>
              <div class="sym">${title}</div>
              <div class="meta">${when}${item.status ? " · " + item.status : ""}</div>
            </div>
          </div>
          <div class="right">
            <div style="color:${isIn ? "var(--mint)" : "#ff8c8c"}">${isIn ? "+" : "−"}${fmtAmt(item.amount)} ${item.symbol}</div>
          </div>
        </div>`;
      })
      .join("");
  } catch (_) {
    box.innerHTML = `<div class="empty">Не удалось загрузить историю.</div>`;
  }
}

async function copyAddr() {
  const el = $("recvAddr");
  const text = (el?.dataset?.full || el?.textContent || "").trim();
  if (!text || text === "—" || text.startsWith("Адрес ещё")) {
    return toast("Адрес ещё не готов");
  }
  try {
    await navigator.clipboard.writeText(text);
    haptic("success");
    toast("Адрес скопирован");
  } catch (_) {
    toast(text);
  }
}

async function shareAddr() {
  const el = $("recvAddr");
  const text = (el?.dataset?.full || el?.textContent || "").trim();
  if (!text || text === "—" || text.startsWith("Адрес ещё")) return toast("Адрес ещё не готов");
  const msg = `${state.recvSymbol}: ${text}`;
  if (tg?.openTelegramLink) {
    tg.openTelegramLink(
      `https://t.me/share/url?url=${encodeURIComponent(text)}&text=${encodeURIComponent(msg)}`
    );
  } else {
    await copyAddr();
  }
}

function availableAmount(symbol, networkKey) {
  const row = state.rows.find(
    (r) => r.symbol === symbol && r.network_key === networkKey
  );
  return Number(row?.amount || 0);
}

function paintSendForm() {
  const symbols = availableSymbols();
  if (!symbols.includes(state.sendSymbol)) state.sendSymbol = symbols[0] || "USDT";

  const assets = $("sendAssets");
  if (assets) {
    assets.innerHTML = symbols
      .map(
        (s) =>
          `<button type="button" class="chip${s === state.sendSymbol ? " active" : ""}" data-send-sym="${s}">${s}</button>`
      )
      .join("");
    assets.querySelectorAll("[data-send-sym]").forEach((btn) => {
      btn.onclick = () => {
        state.sendSymbol = btn.dataset.sendSym;
        const nets = networksForSymbol(state.sendSymbol);
        state.sendNetwork = pickDefaultNetwork(state.sendSymbol, nets);
        paintSendForm();
        haptic("light");
      };
    });
  }

  const nets = networksForSymbol(state.sendSymbol);
  if (!nets.find((n) => n.network_key === state.sendNetwork)) {
    state.sendNetwork = pickDefaultNetwork(state.sendSymbol, nets);
  }
  const netSection = $("sendNetSection");
  const netBox = $("sendNets");
  if (netSection) netSection.classList.toggle("hidden", !nets.length);
  if (netBox) {
    netBox.innerHTML = nets
      .map(
        (n) =>
          `<button type="button" class="chip${n.network_key === state.sendNetwork ? " active" : ""}" data-send-net="${n.network_key}">${n.network}</button>`
      )
      .join("");
    netBox.querySelectorAll("[data-send-net]").forEach((btn) => {
      btn.onclick = () => {
        state.sendNetwork = btn.dataset.sendNet;
        paintSendForm();
        haptic("light");
      };
    });
  }

  const netName =
    nets.find((n) => n.network_key === state.sendNetwork)?.network ||
    NET_LABEL[state.sendNetwork] ||
    state.sendNetwork;
  const avail = availableAmount(state.sendSymbol, state.sendNetwork);
  const amtLabel = $("sendAmtLabel");
  if (amtLabel) {
    amtLabel.textContent = `Сумма · ${state.sendSymbol} · ${netName}${
      avail > 0 ? ` · доступно ${fmtAmt(avail)}` : ""
    }`;
  }

  const mode = state.sendMode === "wallet" ? "wallet" : "user";
  document.querySelectorAll("[data-send-mode]").forEach((el) => {
    el.classList.toggle("active", el.dataset.sendMode === mode);
  });
  const dest = $("sendDest");
  const destLabel = $("sendDestLabel");
  const lead = $("sendLead");
  const foot = $("sendFoot");
  if (mode === "wallet") {
    if (destLabel) destLabel.textContent = "Адрес кошелька";
    if (dest) {
      dest.placeholder =
        state.sendNetwork === "solana" ? "Solana address…" : "0x…";
    }
    if (lead) lead.textContent = "Вывод на внешний адрес — через сеть, нужен газ.";
    if (foot)
      foot.textContent =
        "Проверь сеть и адрес. Неверный адрес = безвозвратная потеря средств.";
  } else {
    if (destLabel) destLabel.textContent = "Кому";
    if (dest) dest.placeholder = "@username";
    if (lead)
      lead.textContent = "Мгновенный перевод пользователю NoriX — без газа.";
    if (foot)
      foot.textContent =
        "Получатель должен хотя бы раз нажать /start в боте.";
  }
  void refreshFeeHint();
}

async function refreshFeeHint() {
  const fee = $("sendFeeHint");
  if (!fee) return;
  const mode = state.sendMode === "wallet" ? "wallet" : "user";
  const gasNote =
    state.sendNetwork === "solana"
      ? "газ сети (SOL) отдельно"
      : "газ сети отдельно";
  let platform = null;
  try {
    const res = await fetch(
      `/miniapp/api/fee?symbol=${encodeURIComponent(state.sendSymbol || "USDT")}`,
      { headers: headers() }
    );
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.enabled && Number(data.fee_usd) > 0) {
      platform = `Комиссия сервиса · ${data.fee_amount} ${data.symbol} ($${data.fee_usd})`;
    }
  } catch (_) {}
  fee.classList.toggle("fee-hint--mint", !!platform);
  if (mode === "wallet") {
    fee.textContent = platform
      ? `${platform} · ${gasNote}`
      : state.sendNetwork === "solana"
        ? "Комиссия сети Solana спишется отдельно (SOL)."
        : "Комиссия сети (газ) спишется в нативной монете сети.";
  } else {
    fee.textContent = platform
      ? `${platform} · без газа · сразу на баланс`
      : "Без сетевой комиссии · зачисление сразу на баланс.";
  }
}

async function doSend() {
  const dest = ($("sendDest")?.value || "").trim();
  const amount = ($("sendAmount")?.value || "").trim();
  if (!dest || !amount) {
    return toast(
      state.sendMode === "wallet"
        ? "Укажи адрес и сумму"
        : "Укажи @username и сумму"
    );
  }
  const btn = $("btnSend");
  if (btn) btn.disabled = true;
  tg?.MainButton?.showProgress?.();
  try {
    const body = {
      amount,
      symbol: state.sendSymbol,
      network_key: state.sendNetwork,
    };
    if (state.sendMode === "wallet") {
      body.to_address = dest;
    } else {
      body.username = dest.replace(/^@/, "");
    }
    const res = await fetch("/miniapp/api/transfer", {
      method: "POST",
      headers: headers(true),
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "Ошибка перевода");
    haptic("success");
    const feeNote =
      data.fee && Number(data.fee) > 0
        ? ` · комиссия ${data.fee} ($${data.fee_usd || "?"})`
        : "";
    if (data.mode === "wallet") {
      toast(
        (data.tx_hash
          ? `Отправлено · ${String(data.tx_hash).slice(0, 10)}…`
          : "Отправлено в сеть ✓") + feeNote
      );
    } else {
      toast("Отправлено в Telegram ✓" + feeNote);
    }
    if ($("sendAmount")) $("sendAmount").value = "";
    await loadWallet();
    go("home");
  } catch (e) {
    haptic("error");
    toast(e.message || e);
  } finally {
    if (btn) btn.disabled = false;
    tg?.MainButton?.hideProgress?.();
  }
}

async function doCreateCheck() {
  const amount = ($("checkAmount").value || "").trim() || "10";
  const btn = $("btnCreateCheck");
  btn.disabled = true;
  tg?.MainButton?.showProgress?.();
  try {
    const res = await fetch("/miniapp/api/checks", {
      method: "POST",
      headers: headers(true),
      body: JSON.stringify({ amount, symbol: "USDT", network_key: "solana" }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "Не удалось создать");
    haptic("success");
    if (data.bot_username) window.__NORIX_BOT__ = data.bot_username;
    if (typeof tg?.switchInlineQuery === "function" && data.code) {
      try {
        tg.switchInlineQuery(`check_${data.code}`);
      } catch (_) {
        const link = data.link || botDeepLink(data.code);
        if (tg?.openTelegramLink) {
          tg.openTelegramLink(
            `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(
              `✦ Тебе чек NoriX на ${data.amount} ${data.symbol}`
            )}`
          );
        } else {
          toast(`Чек ${data.code} создан`);
        }
      }
    } else {
      const link = data.link || botDeepLink(data.code);
      if (tg?.openTelegramLink) {
        const share = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(
          `✦ Тебе чек NoriX на ${data.amount} ${data.symbol}`
        )}`;
        tg.openTelegramLink(share);
      } else {
        toast(`Чек ${data.code} создан`);
      }
    }
    $("checkAmount").value = "";
    await loadChecks();
    await loadWallet();
  } catch (e) {
    haptic("error");
    toast(e.message || e);
  } finally {
    btn.disabled = false;
    tg?.MainButton?.hideProgress?.();
  }
}

async function cancelCheck(code) {
  const ok = tg?.showConfirm
    ? await new Promise((resolve) => {
        tg.showConfirm(`Отменить чек ${code}?`, resolve);
      })
    : confirm(`Отменить чек ${code}?`);
  if (!ok) return;
  try {
    const res = await fetch(`/miniapp/api/checks/${encodeURIComponent(code)}/cancel`, {
      method: "POST",
      headers: headers(),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "Не удалось отменить");
    haptic("success");
    toast("Чек отменён");
    await loadChecks();
    await loadWallet();
  } catch (e) {
    haptic("error");
    toast(e.message || e);
  }
}

// wire
document.querySelectorAll("[data-go]").forEach((el) => {
  el.addEventListener("click", () => go(el.dataset.go));
});
$("btnRefresh").onclick = () => {
  haptic("light");
  loadWallet();
};
$("btnHide").onclick = () => {
  state.hide = !state.hide;
  paintBalance();
  paintAssets();
  haptic("light");
};
$("btnZeros").onclick = () => {
  state.hideZero = !state.hideZero;
  $("btnZeros").textContent = state.hideZero ? "скрыть нули" : "показать нули";
  paintAssets();
};
$("btnCopy").onclick = copyAddr;
$("btnShareAddr").onclick = shareAddr;
$("btnSend").onclick = doSend;
$("btnCreateCheck").onclick = doCreateCheck;
$("btnReloadChecks").onclick = () => {
  haptic("light");
  loadChecks();
};
$("btnReloadHistory").onclick = () => {
  haptic("light");
  loadHistory();
};
$("btnSendMax").onclick = () => {
  const bal = availableAmount(state.sendSymbol, state.sendNetwork);
  if (bal > 0) $("sendAmount").value = String(bal);
  else toast(`Нет ${state.sendSymbol} в этой сети`);
};
$("btnCheckMax").onclick = () => {
  const bal = usdtBalance();
  if (bal > 0) $("checkAmount").value = String(bal);
  else toast("Нет USDT на Solana");
};
document.querySelectorAll("[data-send-mode]").forEach((el) => {
  el.addEventListener("click", () => {
    state.sendMode = el.dataset.sendMode === "wallet" ? "wallet" : "user";
    const dest = $("sendDest");
    if (dest) dest.value = "";
    paintSendForm();
    haptic("light");
  });
});
document.querySelectorAll(".quick [data-amt]").forEach((b) => {
  b.onclick = () => {
    $("sendAmount").value = b.dataset.amt;
    haptic("light");
  };
});
document.querySelectorAll(".quick [data-check]").forEach((b) => {
  b.onclick = () => {
    $("checkAmount").value = b.dataset.check;
    haptic("light");
  };
});

loadWallet();
setMainButton("home");
