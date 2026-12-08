let tg = null;

function invokeTelegramMethod(method, ...args) {
  const callback = tg?.[method];
  if (typeof callback !== "function") return;
  try {
    callback.apply(tg, args);
  } catch (error) {
    console.error("Telegram WebApp method failed", {
      method,
      name: error?.name || "Error",
    });
  }
}

function initializeTelegramWebApp() {
  tg = window.Telegram?.WebApp || null;
  if (!tg) return false;

  invokeTelegramMethod("ready");
  invokeTelegramMethod("expand");
  invokeTelegramMethod("setHeaderColor", "#060a0c");
  invokeTelegramMethod("setBackgroundColor", "#060a0c");
  invokeTelegramMethod("setBottomBarColor", "#060a0c");
  invokeTelegramMethod("enableClosingConfirmation", false);
  document.documentElement.style.colorScheme = "dark";
  document.body.style.background = "#060a0c";
  return true;
}

window.addEventListener("error", (event) => {
  console.error("Mini App JavaScript error", {
    message: event.message || "Resource or script error",
    source: event.filename || "",
    line: event.lineno || 0,
    column: event.colno || 0,
  });
});

window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason;
  console.error("Mini App unhandled promise rejection", {
    name: reason?.name || "UnknownError",
    message: reason instanceof Error ? reason.message : "Non-Error rejection",
  });
});

function paintAccountingBalances() {
  const box = $("accountingBalances");
  if (!box) return;
  box.replaceChildren();
  const rows = state.accountingBalances.filter(
    (balance) => Number(balance.amount) !== 0
  );
  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "Нет зачисленных внутренних средств.";
    box.append(empty);
    return;
  }
  for (const balance of rows) {
    const row = document.createElement("div");
    row.className = "asset-btn";
    const left = document.createElement("div");
    left.className = "asset-left";
    const identity = document.createElement("div");
    const symbol = document.createElement("div");
    symbol.className = "sym";
    symbol.textContent = balance.symbol;
    const network = document.createElement("div");
    network.className = "net";
    network.textContent = balance.network;
    identity.append(symbol, network);
    left.append(identity);
    const amount = document.createElement("div");
    amount.className = "right";
    amount.textContent = state.hide ? "••••" : String(balance.amount);
    row.append(left, amount);
    box.append(row);
  }
}

const state = {
  hide: false,
  hideZero: true,
  total: 0,
  rows: [],
  accountingBalances: [],
  walletId: null,
  walletName: "",
  wallets: [],
  walletOptions: [],
  creatingWallet: false,
  walletCreationBlocked: false,
  pendingWalletCreation: null,
  walletMessage: "Создайте кошелёк в Telegram.",
  userId: null,
  assetNetworks: {},
  evm: "",
  sol: "",
  addresses: {},
  tronDeposits: [],
  tronDepositEnabled: false,
  recvSymbol: "USDT",
  recvNetwork: "solana",
  sendMode: "user", // user | wallet
  sendSymbol: "USDT",
  sendNetwork: "solana",
  checks: [],
  history: [],
  historyFilter: "all",
  view: "home",
  activeQuoteId: null,
  confirmingTransfer: false,
  _mbHandler: null,
};

const NET_LABEL = {
  solana: "Solana",
  ethereum: "Ethereum",
  bsc: "BNB Smart Chain",
  polygon: "Polygon",
  tron_mainnet: "TRON Mainnet",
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
  TRX: "tron_mainnet",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[character]);
}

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
  const h = { "X-Telegram-Init-Data": telegramInitData() };
  if (json) h["Content-Type"] = "application/json";
  return h;
}

const MINIAPP_API_TIMEOUT_MS = 10_000;

function telegramInitData() {
  const initData = window.Telegram?.WebApp?.initData || tg?.initData || "";
  return typeof initData === "string" ? initData.trim() : "";
}

function missingInitDataError() {
  const error = new Error("Telegram initData is unavailable");
  error.code = "missing_init_data";
  return error;
}

async function fetchMiniAppRequest(path, options = {}, responseType = "json") {
  if (!telegramInitData()) throw missingInitDataError();

  const controller = new AbortController();
  const timeout = setTimeout(
    () => controller.abort(),
    MINIAPP_API_TIMEOUT_MS,
  );
  try {
    const response = await fetch(path, {
      ...options,
      headers: {
        ...headers(Boolean(options.body)),
        ...(options.headers || {}),
      },
      signal: controller.signal,
    });
    let data;
    if (responseType === "blob" && response.ok) {
      data = await response.blob();
    } else {
      try {
        data = await response.json();
      } catch (error) {
        if (controller.signal.aborted || error?.name === "AbortError") throw error;
        data = {};
      }
    }
    return { response, data };
  } finally {
    clearTimeout(timeout);
  }
}

async function fetchMiniAppJson(path, options = {}) {
  return fetchMiniAppRequest(path, options);
}

async function fetchMiniAppBlob(path, options = {}) {
  return fetchMiniAppRequest(path, options, "blob");
}

function miniAppResponseError(response, data) {
  const error = new Error(
    typeof data?.detail === "string" ? data.detail : `HTTP ${response.status}`,
  );
  error.status = response.status;
  return error;
}

function miniAppErrorMessage(error, fallback) {
  if (error?.code === "missing_init_data") {
    if (["error", "unavailable"].includes(window.__NORIX_TELEGRAM_SDK_STATUS)) {
      return "Не удалось загрузить Telegram WebApp SDK. Перезапустите Mini App.";
    }
    if (window.__NORIX_TELEGRAM_SDK_STATUS === "timeout") {
      return "Telegram WebApp SDK загружается слишком долго. Нажмите ↻ или откройте Mini App снова.";
    }
    return "Откройте Mini App кнопкой в Telegram-боте NoriX.";
  }
  if (error?.status === 401) {
    return "Сессия Telegram истекла. Закройте и снова откройте Mini App.";
  }
  if (error?.status === 403) {
    return "Нет доступа для этого Telegram-аккаунта.";
  }
  if (error?.name === "AbortError") {
    return "Сервер долго не отвечает. Нажмите ↻, чтобы повторить.";
  }
  return fallback;
}

function showMiniAppMessage(box, message) {
  const empty = document.createElement("div");
  empty.className = "empty";
  empty.textContent = message;
  box.replaceChildren(empty);
}

function pendingQuoteKey(userId) {
  return `norix:miniapp:pending-quote:${userId}`;
}

function createIdempotencyKey() {
  if (typeof crypto?.randomUUID === "function") return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function quoteIntent() {
  const dest = ($("sendDest")?.value || "").trim();
  const amount = ($("sendAmount")?.value || "").trim();
  return {
    wallet_id: state.walletId,
    operation_type: state.sendMode === "wallet" ? "withdrawal" : "ledger_transfer",
    network_key: state.sendNetwork,
    symbol: state.sendSymbol,
    amount: amount.replace(",", "."),
    ...(state.sendMode === "wallet"
      ? { recipient_address: dest }
      : { recipient_username: dest.replace(/^@/, "").toLowerCase() }),
  };
}

function sameQuoteIntent(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function renderQuoteReview(quote) {
  const box = $("quoteReview");
  const details = $("quoteReviewDetails");
  const status = $("quoteReviewStatus");
  if (!box || !details || !status) return;
  details.replaceChildren();

  const isInternal = quote.operation_type === "ledger_transfer";
  const isTronWithdrawal =
    quote.operation_type === "withdrawal" &&
    quote.network === "tron_mainnet" &&
    ["TRX", "USDT"].includes(String(quote.asset || "").toUpperCase());
  const tronStatus = String(quote.withdrawal_status || "").toUpperCase();
  const tronStatusLabels = {
    AWAITING_CONFIRMATION: "Awaiting user confirmation",
    RESERVED: "Pending admin review",
    APPROVED: "Approved · execution disabled",
    SIGNING: "Signing",
    SIGNED: "Signed · not broadcast",
    SUBMITTED: "Broadcast · awaiting confirmation",
    CONFIRMING: "Confirming",
    COMPLETED: "Completed",
    REJECTED: "Rejected",
    FAILED: "Failed",
    UNCERTAIN: "Manual review required",
    MANUAL_REVIEW: "Manual review required",
    CANCELLED: "Cancelled",
    EXPIRED: "Expired",
  };
  const tronStatusMessages = {
    AWAITING_CONFIRMATION:
      "Review the quote and confirm to reserve funds. No transaction is broadcast.",
    RESERVED:
      "Funds are reserved and awaiting admin review. No transaction has been broadcast.",
    APPROVED:
      "Admin review is complete, but signing and broadcast remain disabled.",
    SIGNING:
      "Signing is in progress. Do not submit a duplicate withdrawal.",
    SIGNED:
      "The signed transaction is durably stored but has not been broadcast. Do not retry.",
    SUBMITTED:
      "A broadcast attempt is recorded. Wait for Mainnet confirmation; do not retry.",
    CONFIRMING:
      "The transaction is being checked against solidified Mainnet evidence.",
    COMPLETED:
      "The transaction was verified and settled in the financial ledger.",
    REJECTED:
      "The withdrawal was rejected and its reserved funds were released.",
    FAILED:
      "The on-chain withdrawal failed. Its ledger settlement is being reconciled.",
    UNCERTAIN:
      "The broadcast outcome is uncertain. Do not retry; manual reconciliation is required.",
    MANUAL_REVIEW:
      "Manual reconciliation is required. Do not submit another withdrawal.",
    CANCELLED:
      "The withdrawal was cancelled. No transaction was broadcast.",
    EXPIRED:
      "This quote expired. No transaction was broadcast.",
  };
  const isReviewedWithdrawal = quote.review_required === true;
  const isCompleted =
    quote.execution_status === "completed" || tronStatus === "COMPLETED";
  let statusLabel;
  if (isTronWithdrawal && tronStatusLabels[tronStatus]) {
    statusLabel = tronStatusLabels[tronStatus];
  } else if (isCompleted) {
    statusLabel = "Completed · posted to Nori ledger";
  } else if (quote.execution_status === "processing") {
    statusLabel = "Processing";
  } else if (quote.execution_status === "pending_review") {
    statusLabel = "Pending admin review";
  } else if (quote.execution_status === "failed") {
    statusLabel = "Failed";
  } else if (quote.execution_status === "manual_review") {
    statusLabel = "Manual review required";
  } else if (quote.status === "expired") {
    statusLabel = "Expired";
  } else if (isReviewedWithdrawal) {
    statusLabel = "Awaiting admin review";
  } else if (isInternal) {
    statusLabel = "Awaiting confirmation";
  } else {
    statusLabel = "Quote · not executed";
  }
  const recipient = quote.recipient?.type === "address"
    ? quote.recipient.address
    : quote.recipient?.username
      ? `@${quote.recipient.username}`
      : `NoriX user #${quote.recipient?.user_id ?? "?"}`;
  const networkFee = quote.network_fee;
  const rows = [
    ["Status", statusLabel],
    ["Recipient", recipient],
    ["Network / asset", `${quote.network} · ${quote.asset}`],
    ["Principal", `${quote.amount} ${quote.asset}`],
    ["Recipient receives", `${quote.recipient_amount} ${quote.asset}`],
    [
      "Platform fee",
      `${quote.platform_fee.amount} ${quote.platform_fee.asset} (≈ $${quote.platform_fee.usd})`,
    ],
    [
      "Network fee",
      networkFee.asset
        ? `${networkFee.amount} ${networkFee.asset} (≈ $${networkFee.usd})`
        : `0 (≈ $${networkFee.usd})`,
    ],
    [
      "Total USD equivalent",
      `$${quote.total_cost_usd}`,
    ],
    [
      "Expires",
      new Date(quote.expires_at).toLocaleString(),
    ],
    [
      "Policy",
      quote.policy_version,
    ],
  ];
  for (const [label, value] of rows) {
    const row = document.createElement("p");
    const name = document.createElement("strong");
    name.textContent = `${label}: `;
    row.append(name, document.createTextNode(String(value)));
    details.append(row);
  }
  const debitTitle = document.createElement("p");
  debitTitle.textContent = "Total debit by asset:";
  details.append(debitTitle);
  for (const debit of quote.total_debit_by_asset || []) {
    const row = document.createElement("p");
    row.textContent = `${debit.amount} ${debit.asset}`;
    details.append(row);
  }
  if (isTronWithdrawal && tronStatusMessages[tronStatus]) {
    status.textContent = tronStatusMessages[tronStatus];
  } else if (isCompleted) {
    status.textContent =
      "The internal transfer is committed in the financial journal. No on-chain transaction was created.";
  } else if (quote.execution_status === "manual_review") {
    status.textContent =
      "The transfer needs manual review. Do not retry it; contact support.";
  } else if (quote.execution_status === "pending_review") {
    status.textContent =
      "The withdrawal is awaiting admin review. Funds are reserved; no transaction has been broadcast.";
  } else if (quote.execution_status === "failed") {
    status.textContent =
      "The transfer was not posted. Create a new quote after resolving the issue.";
  } else if (quote.status === "expired") {
    status.textContent = "This quote expired. No transfer was created.";
  } else if (isInternal) {
    status.textContent =
      "Internal USDT ledger transfer. Confirmation is subject to the application's financial execution gate.";
  } else if (isReviewedWithdrawal) {
    status.textContent =
      "Confirming reserves the quoted funds and submits the withdrawal for admin review. No transaction is broadcast.";
  } else if (isTronWithdrawal) {
    status.textContent =
      "TRON Mainnet withdrawals are default-deny. Confirmation, signing, and broadcast remain disabled.";
  } else {
    status.textContent =
      "External withdrawals remain disabled; this quote cannot be executed here.";
  }
  const canConfirm =
    (isInternal || isTronWithdrawal || isReviewedWithdrawal) &&
    quote.status === "quoted" &&
    !quote.execution_status;
  const confirmButton = $("btnConfirmTransfer");
  confirmButton?.classList.toggle("hidden", !canConfirm);
  if (confirmButton) confirmButton.disabled = state.confirmingTransfer;
  if (confirmButton) {
    confirmButton.textContent = isTronWithdrawal
      ? "Confirm TRON withdrawal"
      : isReviewedWithdrawal
        ? "Submit for admin review"
      : "Подтвердить внутренний перевод";
  }
  state.activeQuoteId = canConfirm ? quote.quote_id : null;
  box.classList.remove("hidden");
  $("sendForm")?.classList.add("hidden");
  $("sendModeTabs")?.classList.add("hidden");
  $("btnNewQuote")?.classList.remove("hidden");
  tg?.MainButton?.hide?.();
}

async function fetchStoredQuote(quoteId) {
  let pending = null;
  try {
    pending = JSON.parse(
      localStorage.getItem(pendingQuoteKey(state.userId)) || "null"
    );
  } catch (_) {}
  const isTronWithdrawal =
    pending?.request?.operation_type === "withdrawal" &&
    pending.request.network_key === "tron_mainnet";
  if (isTronWithdrawal) {
    const { response, data } = await fetchMiniAppJson(
      `/tron-withdrawal-quotes/${encodeURIComponent(quoteId)}`,
    );
    if (!response.ok) throw miniAppResponseError(response, data);
    return { ...data.quote, withdrawal_status: data.status };
  }
  const { response, data } = await fetchMiniAppJson(
    `/transfer-quotes/${encodeURIComponent(quoteId)}`,
  );
  if (!response.ok) throw miniAppResponseError(response, data);
  return data;
}

async function restorePendingQuote() {
  if (!state.userId) return;
  const raw = localStorage.getItem(pendingQuoteKey(state.userId));
  if (!raw) return;
  let pending;
  try {
    pending = JSON.parse(raw);
  } catch (_) {
    toast("Локальная запись квоты повреждена. Она не будет исполнена.");
    return;
  }
  if (
    !pending ||
    typeof pending.idempotency_key !== "string" ||
    !pending.idempotency_key ||
    !pending.request ||
    typeof pending.request !== "object"
  ) {
    toast("Локальная запись квоты неполная. Она не будет исполнена.");
    return;
  }
  try {
    let quote;
    if (pending.quote_id) {
      quote = await fetchStoredQuote(pending.quote_id);
    } else {
      const { response, data } = await fetchMiniAppJson("/transfer-quotes", {
        method: "POST",
        headers: headers(true),
        body: JSON.stringify({
          ...pending.request,
          idempotency_key: pending.idempotency_key,
        }),
      });
      quote = data;
      if (!response.ok) {
        if ([400, 403, 404, 422].includes(response.status)) {
          localStorage.removeItem(pendingQuoteKey(state.userId));
        }
        throw miniAppResponseError(response, data);
      }
      if (typeof quote.quote_id !== "string") {
        throw new Error("Сервер не вернул идентификатор квоты");
      }
      pending.quote_id = quote.quote_id;
      localStorage.setItem(pendingQuoteKey(state.userId), JSON.stringify(pending));
    }
    if (
      pending.request.operation_type === "withdrawal" &&
      pending.request.network_key === "tron_mainnet" &&
      quote.status === "quoted"
    ) {
      const { response, data } = await fetchMiniAppJson(
        `/tron-withdrawal-quotes/${encodeURIComponent(quote.quote_id)}/prepare`,
        { method: "POST", headers: headers() },
      );
      if (!response.ok) throw miniAppResponseError(response, data);
      quote = {
        ...data.quote,
        withdrawal_status: data.status,
      };
    }
    renderQuoteReview(quote);
  } catch (error) {
    toast(miniAppErrorMessage(error, error.message || "Не удалось восстановить квоту"));
  }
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
  const { symbol, network_key: networkKey } = checkRoute();
  const row = state.rows.find(
    (r) =>
      String(r.symbol || "").toUpperCase() === symbol &&
      r.network_key === networkKey
  );
  return Number(row?.amount || 0);
}

function checkRoute() {
  const symbols = availableSymbols();
  const symbol = symbols.includes("USDT") ? "USDT" : symbols[0] || "";
  const networks = networksForSymbol(symbol);
  const networkKey = pickDefaultNetwork(symbol, networks);
  return {
    symbol,
    network_key: networkKey,
    network: networks.find((item) => item.network_key === networkKey)?.network || "",
  };
}

function paintCheckAssetLabel() {
  const label = $("checkAssetLabel");
  if (!label) return;
  const route = checkRoute();
  label.textContent = route.symbol
    ? `Сумма ${route.symbol} · ${route.network}`
    : "Нет доступного маршрута";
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
  if (name === "wallets") void loadWalletManagement();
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
    text = "Рассчитать квоту";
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
  if (!state.walletId) {
    box.textContent = "";
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = state.walletMessage;
    box.append(empty);
    return;
  }
  if (!rows.length) {
    box.innerHTML = `<div class="empty">On-chain остатки пока пусты. Откройте «Получить», чтобы увидеть адрес выбранного кошелька.</div>`;
    return;
  }
  box.innerHTML = rows
    .map((b) => {
      const cls = escapeHtml(ASSET_CLASS[b.symbol] || "default");
      const rawSymbol = String(b.symbol || "?");
      const symbol = escapeHtml(rawSymbol);
      const network = escapeHtml(b.network || "");
      const letter = escapeHtml(rawSymbol[0]);
      return `<button type="button" class="asset-btn" data-sym="${symbol}">
        <div class="asset-left">
          <div class="badge ${cls}">${letter}</div>
          <div>
            <div class="sym">${symbol}</div>
            <div class="net">${network}</div>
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
  return [];
}

function pickDefaultNetwork(sym, nets) {
  const preferred = DEFAULT_NET[String(sym || "").toUpperCase()];
  if (preferred && nets.find((n) => n.network_key === preferred)) return preferred;
  return nets[0]?.network_key || "";
}

function availableSymbols() {
  const preferred = ["USDT", "USDC", "SOL", "ETH", "BNB", "POL"];
  const fromCatalog = Object.keys(state.assetNetworks || {});
  const fromRows = state.rows.map((r) => r.symbol);
  const symbols = [...new Set([...fromCatalog, ...fromRows].filter(Boolean))];
  symbols.sort((a, b) => {
    const ia = preferred.indexOf(a);
    const ib = preferred.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  });
  return symbols;
}

function addressForNetwork(key) {
  if (!key) return "";
  return state.addresses?.[key] || "";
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
        `<button type="button" class="chip${n.network_key === state.recvNetwork ? " active" : ""}" data-net="${escapeHtml(n.network_key)}">${escapeHtml(n.network)}</button>`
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
  if (!state.walletId) {
    $("recvAssets").textContent = "";
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = state.walletMessage;
    $("recvAssets").append(empty);
    showReceive();
    return;
  }
  const symbols = availableSymbols();
  if (!symbols.includes(state.recvSymbol)) state.recvSymbol = symbols[0] || "";
  $("recvAssets").innerHTML = symbols
    .map(
      (s) =>
        `<button type="button" class="chip${s === state.recvSymbol ? " active" : ""}" data-sym="${escapeHtml(s)}">${escapeHtml(s)}</button>`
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

  $("recvMeta").textContent = sym ? `${sym} · ${netName}` : "Кошелёк не выбран";
  const addrEl = $("recvAddr");
  if (addrEl) {
    if (addr) {
      addrEl.dataset.full = addr;
      addrEl.textContent = addr;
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
      : state.walletId
        ? "Адрес для этой сети не найден. Выберите совместимый кошелёк в Telegram."
        : state.walletMessage;
  }

  const img = $("recvQrImg");
  if (img) {
    if (addr) {
      const requestAddress = addr;
      img.dataset.requestedAddress = requestAddress;
      if (img.dataset.objectUrl) URL.revokeObjectURL(img.dataset.objectUrl);
      delete img.dataset.objectUrl;
      img.removeAttribute("src");
      img.classList.add("hidden");
      fetchMiniAppBlob(
        `/miniapp/api/qr.png?data=${encodeURIComponent(addr)}&t=${Date.now()}`,
      )
        .then(({ response, data }) => {
          if (!response.ok) throw miniAppResponseError(response, data);
          return data;
        })
        .then((blob) => {
          if (img.dataset.requestedAddress !== requestAddress) return;
          if (img.dataset.objectUrl) URL.revokeObjectURL(img.dataset.objectUrl);
          img.dataset.objectUrl = URL.createObjectURL(blob);
          img.src = img.dataset.objectUrl;
          img.classList.remove("hidden");
          img.alt = `QR ${sym}`;
        })
        .catch(() => {
          if (img.dataset.requestedAddress !== requestAddress) return;
          img.classList.add("hidden");
          img.alt = "QR недоступен";
          if (warn) warn.textContent = "Не удалось загрузить QR-код. Обновите Mini App.";
        });
    } else {
      if (img.dataset.objectUrl) URL.revokeObjectURL(img.dataset.objectUrl);
      delete img.dataset.objectUrl;
      delete img.dataset.requestedAddress;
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

function walletCreationStorageKey() {
  return state.userId ? `norix:miniapp:pending-wallet:${state.userId}` : "";
}

function parsePendingWalletCreation(serialized) {
  if (!serialized) return null;
  const pending = JSON.parse(serialized);
  if (
    !pending ||
    typeof pending.idempotency_key !== "string" ||
    !pending.idempotency_key ||
    !pending.intent ||
    typeof pending.intent.network_key !== "string" ||
    !Number.isInteger(pending.intent.asset_token_id) ||
    !(pending.intent.name === null || typeof pending.intent.name === "string")
  ) {
    throw new TypeError("Invalid pending wallet creation");
  }
  return pending;
}

function walletRouteLabel(wallet) {
  const route = state.walletOptions.find(
    (option) =>
      option.network_id === wallet.network_id &&
      option.asset_token_id === wallet.asset_token_id,
  );
  return route
    ? `${route.symbol} · ${route.network_name}`
    : `Network ${wallet.network_id}`;
}

function paintWalletOptions() {
  const select = $("walletCreateRoute");
  if (!select) return;
  select.replaceChildren();
  if (!state.walletOptions.length) {
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "Нет доступных маршрутов";
    select.append(empty);
  }
  for (const route of state.walletOptions) {
    const option = document.createElement("option");
    option.value = `${route.network_key}:${route.asset_token_id}`;
    option.textContent = `${route.symbol} · ${route.network_name}`;
    select.append(option);
  }
  const button = $("btnCreateWallet");
  if (button) {
    button.disabled =
      state.creatingWallet ||
      state.walletCreationBlocked ||
      state.walletOptions.length === 0;
    button.textContent = state.walletCreationBlocked
      ? "Запрос требует проверки"
      : state.pendingWalletCreation
        ? "Повторить создание"
        : "Создать кошелёк";
  }
}

function paintWalletManagement() {
  const selectedSummary = $("selectedWallet");
  const selected = state.wallets.find((wallet) => wallet.id === state.walletId);
  if (selectedSummary) {
    selectedSummary.textContent = selected
      ? `${selected.name} · ${walletRouteLabel(selected)}`
      : "Кошелёк не выбран";
  }

  const list = $("walletsList");
  if (!list) return;
  list.replaceChildren();
  if (!state.wallets.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "Пока нет кошельков. Создайте первый ниже.";
    list.append(empty);
  }

  for (const wallet of state.wallets) {
    const card = document.createElement("article");
    card.className = "wallet-card";
    const head = document.createElement("div");
    head.className = "wallet-card-head";
    const name = document.createElement("div");
    name.className = "wallet-card-name";
    name.textContent = wallet.name;
    const status = document.createElement("span");
    status.className = wallet.id === state.walletId ? "status-active" : "status-other";
    status.textContent = wallet.id === state.walletId ? "Выбран" : "Активен";
    head.append(name, status);
    card.append(head);

    const route = document.createElement("div");
    route.className = "wallet-card-route";
    route.textContent = `${walletRouteLabel(wallet)} · ${wallet.mode}`;
    card.append(route);

    for (const item of wallet.addresses || []) {
      const address = document.createElement("div");
      address.className = "wallet-card-address";
      address.textContent = item.address;
      card.append(address);
    }

    const actions = document.createElement("div");
    actions.className = "wallet-card-actions";
    if (wallet.id !== state.walletId) {
      const selectButton = document.createElement("button");
      selectButton.type = "button";
      selectButton.textContent = "Выбрать";
      selectButton.onclick = () => void selectWallet(wallet.id);
      actions.append(selectButton);
    }
    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.maxLength = 64;
    nameInput.value = wallet.name;
    nameInput.setAttribute("aria-label", `Новое название: ${wallet.name}`);
    const renameButton = document.createElement("button");
    renameButton.type = "button";
    renameButton.textContent = "Переименовать";
    renameButton.onclick = () => void renameWallet(wallet.id, nameInput.value);
    actions.append(nameInput, renameButton);
    card.append(actions);
    list.append(card);
  }
}

async function loadWalletManagement() {
  const list = $("walletsList");
  const hint = $("walletManagementHint");
  state.wallets = [];
  state.walletOptions = [];
  state.walletCreationBlocked = false;
  paintWalletOptions();
  if (list) {
    list.setAttribute("aria-busy", "true");
    list.replaceChildren();
    const loading = document.createElement("div");
    loading.className = "empty";
    loading.textContent = "Загрузка кошельков…";
    list.append(loading);
  }
  try {
    const [walletResponse, optionsResponse] = await Promise.all([
      fetchMiniAppJson("/wallets"),
      fetchMiniAppJson("/wallet-options"),
    ]);
    if (!walletResponse.response.ok) {
      throw miniAppResponseError(walletResponse.response, walletResponse.data);
    }
    if (!optionsResponse.response.ok) {
      throw miniAppResponseError(optionsResponse.response, optionsResponse.data);
    }
    if (
      !Array.isArray(walletResponse.data) ||
      walletResponse.data.some(
        (wallet) =>
          !Number.isInteger(wallet.id) ||
          typeof wallet.name !== "string" ||
          !Array.isArray(wallet.addresses),
      ) ||
      !Array.isArray(optionsResponse.data) ||
      optionsResponse.data.some(
        (option) =>
          typeof option.network_key !== "string" ||
          typeof option.network_name !== "string" ||
          !Number.isInteger(option.network_id) ||
          !Number.isInteger(option.asset_token_id) ||
          typeof option.symbol !== "string",
      )
    ) {
      throw new TypeError("Invalid wallet management response");
    }
    state.wallets = walletResponse.data;
    state.walletOptions = optionsResponse.data;
    const storageKey = walletCreationStorageKey();
    try {
      const storedPending = storageKey ? localStorage.getItem(storageKey) : null;
      state.pendingWalletCreation = parsePendingWalletCreation(storedPending);
    } catch (error) {
      state.walletCreationBlocked = true;
      throw error;
    }
    paintWalletOptions();
    if (state.pendingWalletCreation) {
      const route = state.walletOptions.find(
        (option) =>
          option.network_key === state.pendingWalletCreation.intent.network_key &&
          option.asset_token_id ===
            state.pendingWalletCreation.intent.asset_token_id,
      );
      if (route) {
        $("walletCreateRoute").value =
          `${route.network_key}:${route.asset_token_id}`;
      }
      $("walletCreateName").value =
        state.pendingWalletCreation.intent.name || "";
    }
    paintWalletManagement();
    if (hint) {
      hint.textContent = state.walletOptions.length
        ? "Выберите активный кошелёк или создайте отдельный для настроенного testnet-маршрута."
        : "Создание недоступно: нет настроенных testnet-маршрутов.";
    }
  } catch (error) {
    console.error("Mini App wallet management request failed", {
      name: error?.name || "UnknownError",
      status: error?.status,
    });
    if (state.walletCreationBlocked) {
      paintWalletManagement();
    } else if (list) {
      showMiniAppMessage(
        list,
        miniAppErrorMessage(error, "Не удалось загрузить список кошельков."),
      );
    }
    paintWalletOptions();
    if (hint) {
      hint.textContent = state.walletCreationBlocked
        ? "Не удалось восстановить защиту незавершённого запроса. Создание новых кошельков заблокировано."
        : "Не удалось загрузить управление кошельками.";
    }
  } finally {
    if (list) list.setAttribute("aria-busy", "false");
  }
}

async function selectWallet(walletId) {
  try {
    const { response, data } = await fetchMiniAppJson(
      `/wallets/${encodeURIComponent(walletId)}/select`,
      { method: "POST", headers: headers() },
    );
    if (!response.ok) throw miniAppResponseError(response, data);
    await loadWallet();
    await loadWalletManagement();
    toast("Кошелёк выбран");
  } catch (error) {
    toast(miniAppErrorMessage(error, "Не удалось выбрать кошелёк."));
  }
}

async function renameWallet(walletId, name) {
  const cleanName = String(name || "").trim();
  if (!cleanName) return toast("Введите название кошелька");
  try {
    const { response, data } = await fetchMiniAppJson(
      `/wallets/${encodeURIComponent(walletId)}`,
      {
        method: "PATCH",
        headers: headers(true),
        body: JSON.stringify({ name: cleanName }),
      },
    );
    if (!response.ok) throw miniAppResponseError(response, data);
    await loadWalletManagement();
    await loadWallet();
    toast("Название обновлено");
  } catch (error) {
    toast(miniAppErrorMessage(error, "Не удалось переименовать кошелёк."));
  }
}

async function createWallet() {
  if (state.creatingWallet) return;
  if (state.walletCreationBlocked) {
    return toast("Незавершённый запрос требует проверки перед новым кошельком");
  }
  const [networkKey, tokenId] = String($("walletCreateRoute")?.value || "").split(":");
  const assetTokenId = Number(tokenId);
  if (!networkKey || !Number.isInteger(assetTokenId) || assetTokenId <= 0) {
    return toast("Выберите доступную монету и сеть");
  }
  const intent = {
    name: String($("walletCreateName")?.value || "").trim() || null,
    network_key: networkKey,
    asset_token_id: assetTokenId,
  };
  const storageKey = walletCreationStorageKey();
  if (!storageKey) return toast("Обновите Mini App и повторите попытку");
  let pending = state.pendingWalletCreation;
  if (
    pending &&
    JSON.stringify(pending.intent) !== JSON.stringify(intent)
  ) {
    return toast("Повторите незавершённый запрос без изменения параметров");
  }
  if (!pending) {
    try {
      pending = {
        intent,
        idempotency_key: createIdempotencyKey(),
      };
      localStorage.setItem(storageKey, JSON.stringify(pending));
      state.pendingWalletCreation = pending;
    } catch (error) {
      state.walletCreationBlocked = true;
      paintWalletOptions();
      console.error("Mini App wallet idempotency storage failed", {
        name: error?.name || "UnknownError",
      });
      return toast("Не удалось сохранить защиту от повторного создания");
    }
  }

  state.creatingWallet = true;
  paintWalletOptions();
  try {
    const { response, data } = await fetchMiniAppJson("/wallets", {
      method: "POST",
      headers: headers(true),
      body: JSON.stringify({
        ...pending.intent,
        idempotency_key: pending.idempotency_key,
      }),
    });
    if (!response.ok) {
      if ([400, 403, 404, 409, 422].includes(response.status)) {
        localStorage.removeItem(storageKey);
        state.pendingWalletCreation = null;
        state.walletCreationBlocked = false;
      }
      throw miniAppResponseError(response, data);
    }
    if (!data || !Number.isInteger(data.id) || data.id <= 0) {
      throw new TypeError("Invalid created wallet response");
    }
    localStorage.removeItem(storageKey);
    state.pendingWalletCreation = null;
    state.walletCreationBlocked = false;
    $("walletCreateName").value = "";
    await loadWallet();
    await loadWalletManagement();
    toast("Кошелёк создан");
  } catch (error) {
    toast(miniAppErrorMessage(error, "Не удалось создать кошелёк."));
  } finally {
    state.creatingWallet = false;
    paintWalletOptions();
  }
}

async function loadWallet() {
  $("subtitle").textContent = "синхронизация…";
  $("pillLive").textContent = "…";
  try {
    const { response, data } = await fetchMiniAppJson("/miniapp/api/wallet");
    if (!response.ok) throw miniAppResponseError(response, data);
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new TypeError("Invalid wallet response");
    }
    if (
      !Array.isArray(data.balances) ||
      !Array.isArray(data.accounting_balances) ||
      typeof data.accounting_total_usd !== "string" ||
      !Array.isArray(data.tron_deposits) ||
      !data.addresses ||
      typeof data.addresses !== "object" ||
      Array.isArray(data.addresses) ||
      !data.asset_networks ||
      typeof data.asset_networks !== "object" ||
      Array.isArray(data.asset_networks)
    ) {
      throw new TypeError("Invalid wallet response shape");
    }
    state.walletId =
      Number.isInteger(data.wallet_id) && data.wallet_id > 0
        ? data.wallet_id
        : null;
    state.walletName =
      typeof data.wallet_name === "string" ? data.wallet_name : "";
    state.walletMessage = data.wallet_message || "Создайте кошелёк в Telegram.";
    state.total = Number(data.accounting_total_usd);
    state.evm = data.address || "";
    state.sol = data.sol_address || "";
    state.addresses = data.addresses || {};
    state.tronDeposits = data.tron_deposits || [];
    state.tronDepositEnabled = data.tron_deposit_enabled === true;
    state.rows = data.balances || [];
    state.accountingBalances = data.accounting_balances || [];
    state.assetNetworks = data.asset_networks || {};
    const configuredNetworks = [
      ...new Set(
        Object.values(state.assetNetworks)
          .flat()
          .map((route) => route.network)
          .filter(Boolean),
      ),
    ];
    const networksLabel = $("pillNetworks");
    if (networksLabel) {
      networksLabel.textContent = configuredNetworks.length
        ? configuredNetworks.join(" · ")
        : "Маршруты недоступны";
    }
    if (data.bot_username) window.__NORIX_BOT__ = data.bot_username;
    const live = state.rows.filter((b) => Number(b.amount) > 0).length;
    const credited = state.accountingBalances.filter(
      (balance) => Number(balance.amount) !== 0
    ).length;
    const accountingSummary = credited
      ? `${credited} зачисленных позиций`
      : "нет зачислений";
    $("subtitle").textContent = !state.walletId
      ? data.wallet_message || "создайте кошелёк в Telegram"
      : live
        ? `${accountingSummary} · ${live} on-chain активов`
        : `${accountingSummary} · нет on-chain активов`;
    $("pillLive").textContent = !state.walletId
      ? "нет кошелька"
      : live
        ? `${live} on-chain`
        : "нет on-chain";
    const u = data.user || tg?.initDataUnsafe?.user;
    if (u) {
      state.userId = String(u.id);
      $("userHint").textContent = u.username
        ? `@${u.username}`
        : u.first_name || "кошелёк";
    }
    const selectedWallet = $("selectedWallet");
    if (selectedWallet) {
      selectedWallet.textContent = state.walletName || "Кошелёк не выбран";
    }
    paintBalance();
    paintAssets();
    paintAccountingBalances();
    paintTronDeposits();
    paintRecvAssets();
    paintSendForm();
    paintCheckAssetLabel();
    if (state.walletId) void restorePendingQuote();
  } catch (error) {
    const message = miniAppErrorMessage(
      error,
      "Не удалось загрузить кошелёк. Запустите Mini App кнопкой в NoriX.",
    );
    state.walletMessage = message;
    const authenticationError =
      error?.status === 401 ||
      error?.status === 403 ||
      error?.code === "missing_init_data";
    if (authenticationError) {
      state.walletId = null;
      state.walletName = "";
      state.total = 0;
      state.evm = "";
      state.sol = "";
      state.addresses = {};
      state.tronDeposits = [];
      state.tronDepositEnabled = false;
      state.rows = [];
      state.accountingBalances = [];
      state.assetNetworks = {};
      state.userId = null;
      paintBalance();
      paintAssets();
      paintAccountingBalances();
      paintTronDeposits();
      paintRecvAssets();
      paintSendForm();
      const selectedWallet = $("selectedWallet");
      if (selectedWallet) selectedWallet.textContent = "Кошелёк не выбран";
    }
    $("subtitle").textContent = message;
    $("pillLive").textContent =
      authenticationError ? "нужен вход" : "offline";
    $("assets").textContent = message;
    console.error("Mini App wallet request failed", {
      name: error?.name || "UnknownError",
      status: error?.status,
    });
  }
}

function paintTronDeposits() {
  const title = $("tronDepositTitle");
  const notice = $("tronDepositNotice");
  const items = $("tronDepositItems");
  if (!notice || !items) return;
  if (title) {
    title.textContent = state.tronDepositEnabled
      ? "TRON TRC-20 · USDT"
      : "TRON Mainnet · депозиты отключены";
  }
  notice.textContent = state.tronDepositEnabled
    ? "Поддерживается USDT в сети TRON TRC-20."
    : "Депозиты TRON Mainnet сейчас отключены. Не отправляйте сюда средства.";
  items.replaceChildren();
  const labels = {
    OBSERVED: "Обнаружен · проверка данных",
    PENDING_CONFIRMATIONS: "Ожидает подтверждения сети",
    CONFIRMED: "Подтверждён · ожидает зачисления",
    CREDIT_PENDING: "Подтверждён · зачисление ожидает",
    CREDITED: "Зачислен на баланс",
    CREDIT_REJECTED: "Отклонён для зачисления",
    CREDIT_REVIEW_REQUIRED: "Требуется ручная проверка",
    REORG_DETECTED: "Проверка расхождения сети",
    REVERSED: "Отменён после сверки",
    MANUALLY_REVIEWED: "На ручной сверке",
  };
  for (const deposit of state.tronDeposits) {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    const detail = document.createElement("span");
    const hash = document.createElement("code");
    title.textContent = `${deposit.amount} ${deposit.asset} · ${labels[deposit.status] || "Статус неизвестен"}`;
    const confirmations = Number.isInteger(deposit.confirmations)
      ? ` · подтверждений ${deposit.confirmations}`
      : "";
    detail.textContent =
      `${deposit.network} · блок ${deposit.block_number}${confirmations}` +
      ` · зачисление ${deposit.crediting_status || "не ожидается"}`;
    hash.textContent = deposit.tx_hash;
    item.append(title, detail, hash);
    items.append(item);
  }
  if (!state.tronDeposits.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет зарегистрированных депозитов TRON.";
    items.append(empty);
  }
}

async function loadChecks() {
  const box = $("checksList");
  if (!box) return;
  box.setAttribute("aria-busy", "true");
  box.innerHTML = `<div class="skeleton"></div><div class="skeleton"></div>`;
  try {
    const { response, data } = await fetchMiniAppJson("/miniapp/api/checks");
    if (!response.ok) throw miniAppResponseError(response, data);
    if (!data || !Array.isArray(data.checks)) {
      throw new TypeError("Invalid checks response");
    }
    state.checks = data.checks;
    if (!state.checks.length) {
      showMiniAppMessage(
        box,
        "Пока нет чеков. Создай первый выше и отправь его в чат.",
      );
      return;
    }
    box.innerHTML = state.checks
      .map((c) => {
        const active = c.status === "active";
        const code = escapeHtml(c.code);
        const amount = escapeHtml(fmtAmt(c.amount));
        const symbol = escapeHtml(c.symbol);
        const status = escapeHtml(c.status);
        const claimLabels = {
          pending_review: "ожидает проверки",
          approved: "одобрена",
          processing: "обрабатывается",
          completed: "выплачена",
          rejected: "отклонена",
          failed: "ошибка выплаты",
          uncertain: "проверяется",
          expired: "истекла",
          cancelled: "отменена",
        };
        const claimSummary = Array.isArray(c.claims)
          ? c.claims
              .map((claim) =>
                Object.prototype.hasOwnProperty.call(claimLabels, claim.status)
                  ? claimLabels[claim.status]
                  : "статус неизвестен",
              )
              .join(", ")
          : "";
        return `<div class="check">
          <div class="check-row">
            <div>
              <div class="sym">${amount} ${symbol}</div>
              <div class="code">${code}</div>
            </div>
            <div class="right">
              <div class="${active ? "status-active" : "status-other"}">${status}</div>
              <div class="meta">${escapeHtml(c.activations_used)}/${escapeHtml(c.max_activations)}</div>
            </div>
          </div>
          ${claimSummary ? `<div class="meta">Заявки: ${claimSummary}</div>` : ""}
          ${
            active
              ? `<div class="check-actions">
            <button type="button" data-share="${code}" data-amt="${escapeHtml(c.amount)}" data-sym="${symbol}">Отправить</button>
            <button type="button" data-copy="${code}">Ссылка</button>
            <button type="button" class="danger" data-cancel="${code}">Отмена</button>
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
  } catch (error) {
    showMiniAppMessage(
      box,
      miniAppErrorMessage(error, "Не удалось загрузить чеки. Попробуйте снова."),
    );
    console.error("Mini App checks request failed", {
      name: error?.name || "UnknownError",
      status: error?.status,
    });
  } finally {
    box.setAttribute("aria-busy", "false");
  }
}

async function loadHistory() {
  const box = $("historyList");
  if (!box) return;

  box.setAttribute("aria-busy", "true");
  box.innerHTML = `<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>`;
  try {
    const { response, data } = await fetchMiniAppJson("/miniapp/api/history");
    if (!response.ok) throw miniAppResponseError(response, data);
    if (!data || !Array.isArray(data.items)) {
      throw new TypeError("Invalid history response");
    }
    state.history = data.items;
    if (!state.history.length) {
      showMiniAppMessage(
        box,
        "Пока пусто. Получи, отправь или создай чек — появится здесь.",
      );
      return;
    }
    const visibleHistory = state.history.filter((item) => {
      if (state.historyFilter === "all") return true;
      const isDeposit =
        item.direction === "deposit" ||
        item.direction === "in" ||
        item.direction === "DEPOSIT";
      return state.historyFilter === "deposit" ? isDeposit : !isDeposit;
    });
    if (!visibleHistory.length) {
      showMiniAppMessage(
        box,
        state.historyFilter === "deposit"
          ? "Поступлений пока нет."
          : "Расходов пока нет.",
      );
      return;
    }
    const claimStatusLabels = {
      pending_review: "ожидает проверки",
      approved: "одобрена",
      processing: "обрабатывается",
      completed: "выплачена",
      rejected: "отклонена",
      failed: "ошибка выплаты",
      uncertain: "проверяется",
      expired: "истекла",
      cancelled: "отменена",
    };
    const chainStatusLabels = {
      pending: "ожидает подтверждения",
      confirming: "подтверждается сетью",
      confirmed: "подтверждена",
      signing: "подписывается",
      broadcast: "отправлена в сеть",
      failed: "не выполнена",
      cancelled: "отменена",
      uncertain: "проверяется · не отправляйте повторно",
      processing: "обрабатывается",
      completed: "завершена",
      awaiting_credit: "подтверждена · ожидает зачисления",
      review_required: "требуется проверка",
      reversed: "отменена после сверки",
      pending_review: "ожидает проверки",
      approved: "одобрена · исполнение ожидает",
      signed: "подписана · ожидает отправки",
      awaiting_confirmation: "ожидает подтверждения пользователя",
      rejected: "отклонена",
      expired: "истекла",
    };
    const depositConfirmationLabels = {
      pending: "ожидает подтверждения",
      confirmed: "подтверждён",
    };
    const depositCreditingLabels = {
      credited: "зачислен",
      pending: "ожидает зачисления",
      review_required: "требуется проверка",
      rejected: "отклонён",
      not_eligible: "не подлежит зачислению",
    };
    const ledgerTitles = {
      transfer: "Внутренний перевод",
      check_claim: "Получение чека",
      invoice_pay: "Оплата счёта",
      fee: "Комиссия",
      adjust: "Корректировка баланса",
    };
    const withdrawalStatusLabels = {
      pending_review: "ожидает проверки",
      approved: "одобрен · исполнение ожидает",
      signing: "подписывается",
      signed: "подписана · ожидает отправки",
      broadcast: "отправлен в сеть",
      confirming: "подтверждается сетью",
      awaiting_confirmation: "ожидает подтверждения пользователя",
      confirmed: "подтверждён",
      processing: "обрабатывается",
      uncertain: "проверяется · не отправляйте повторно",
      completed: "завершён",
      rejected: "отклонён",
      failed: "не выполнен",
      cancelled: "отменён",
      expired: "истёк",
    };
    box.innerHTML = visibleHistory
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
          item.kind === "tron_deposit"
            ? item.symbol === "TRX"
              ? "TRON TRX депозит"
              : "TRON TRC-20 депозит"
            : item.kind === "reviewed_withdrawal"
              ? "Внешний вывод"
            : item.kind === "internal_transfer"
              ? "Внутренний перевод · Nori"
            : item.kind === "check_claim"
              ? "Заявка на получение чека"
            : item.kind === "ledger"
            ? Object.prototype.hasOwnProperty.call(ledgerTitles, item.status)
              ? ledgerTitles[item.status]
              : "Учётная операция"
            : isIn
              ? "Пополнение"
              : "Вывод";
        const safeTitle = escapeHtml(title);
        const amount = escapeHtml(fmtAmt(item.amount));
        const symbol = escapeHtml(item.symbol);
        const network = escapeHtml(item.network || "");
        const counterparty = escapeHtml(item.counterparty_user_id ?? "—");
        const wallet = escapeHtml(item.wallet || "");
        const identity = item.transaction_id
          ? ` · #${escapeHtml(item.transaction_id)}`
          : item.quote_id
            ? ` · ${escapeHtml(String(item.quote_id).slice(0, 8))}`
            : "";
        const feeLabels = {
          service: "комиссия сервиса",
          network_actual: "комиссия сети",
          network_estimate: "оценка комиссии сети",
        };
        const feeSummary = Array.isArray(item.fees)
          ? item.fees
              .map((fee) => {
                const label = feeLabels[fee.type] || "комиссия";
                const amount = fee.amount
                  ? `${fee.amount} ${fee.asset || ""}`.trim()
                  : "";
                const usd = fee.amount_usd ? `≈ $${fee.amount_usd}` : "";
                return `${escapeHtml(label)} ${escapeHtml([amount, usd].filter(Boolean).join(" "))}`.trim();
              })
              .filter(Boolean)
              .join(" · ")
          : "";
        const chainStatus = escapeHtml(
          chainStatusLabels[item.status] || item.status || "",
        );
        return `<div class="hist-item">
          <div class="hist-left">
            <div class="dir ${isIn ? "in" : "out"}">${isIn ? "↓" : "↑"}</div>
            <div>
              <div class="sym">${safeTitle}</div>
              <div class="meta">${when}${identity}${
                wallet ? ` · ${wallet}` : ""
              }${network ? ` · ${network}` : ""}${
                feeSummary ? ` · ${feeSummary}` : ""
              }${
                item.kind === "reviewed_withdrawal"
                  ? ` · ${escapeHtml(withdrawalStatusLabels[item.status] || "статус неизвестен")}`
                  : item.kind === "tron_deposit"
                  ? ` · подтверждение ${escapeHtml(depositConfirmationLabels[item.confirmation_status] || "неизвестно")} · зачисление ${escapeHtml(depositCreditingLabels[item.crediting_status] || "неизвестно")}`
                    : item.kind === "internal_transfer"
                      ? ` · проведён · ${network} · пользователь #${counterparty}`
                    : item.kind === "check_claim"
                      ? ` · ${escapeHtml(claimStatusLabels[item.status] || "статус неизвестен")}`
                    : item.kind === "ledger"
                      ? " · проведено"
                  : item.status
                    ? ` · ${chainStatus}`
                    : ""
              }</div>
            </div>
          </div>
          <div class="right">
            <div style="color:${isIn ? "var(--mint)" : "#ff8c8c"}">${isIn ? "+" : "−"}${amount} ${symbol}</div>
          </div>
        </div>`;
      })
      .join("");
  } catch (error) {
    const errorName = error?.name || "UnknownError";
    console.error("Mini App history request failed", {
      name: errorName,
      status: error?.status,
    });
    showMiniAppMessage(
      box,
      miniAppErrorMessage(
        error,
        "Не удалось загрузить историю. Проверьте соединение и попробуйте снова.",
      ),
    );
  } finally {
    box.setAttribute("aria-busy", "false");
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
  if (state.sendMode === "user") {
    const accountingBalance = state.accountingBalances.find(
      (row) =>
        String(row.symbol || "").toUpperCase() === String(symbol).toUpperCase() &&
        row.network === networkKey
    );
    return String(accountingBalance?.amount || "0");
  }
  const row = state.rows.find(
    (r) => r.symbol === symbol && r.network_key === networkKey
  );
  return Number(row?.amount || 0);
}

function paintSendForm() {
  const mode = state.sendMode === "wallet" ? "wallet" : "user";
  const symbols =
    mode === "user"
      ? networksForSymbol("USDT").length
        ? ["USDT"]
        : []
      : availableSymbols();
  if (!symbols.includes(state.sendSymbol)) state.sendSymbol = symbols[0] || "USDT";

  const assets = $("sendAssets");
  if (assets) {
    assets.innerHTML = symbols
      .map(
        (s) =>
          `<button type="button" class="chip${s === state.sendSymbol ? " active" : ""}" data-send-sym="${escapeHtml(s)}">${escapeHtml(s)}</button>`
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
          `<button type="button" class="chip${n.network_key === state.sendNetwork ? " active" : ""}" data-send-net="${escapeHtml(n.network_key)}">${escapeHtml(n.network)}</button>`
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

  document.querySelectorAll("[data-send-mode]").forEach((el) => {
    el.classList.toggle("active", el.dataset.sendMode === mode);
  });
  const dest = $("sendDest");
  const destLabel = $("sendDestLabel");
  const lead = $("sendLead");
  const foot = $("sendFoot");
  if (!state.walletId) {
    if (lead) lead.textContent = state.walletMessage;
    if (foot) foot.textContent = "После этого обновите Mini App.";
  } else if (!nets.length) {
    if (lead)
      lead.textContent =
        mode === "user"
          ? "Для внутреннего перевода выберите кошелёк с поддержкой USDT."
          : "Для этой сети нет доступного маршрута выбранного кошелька.";
    if (foot) foot.textContent = "Сначала выберите совместимый кошелёк в Telegram.";
  } else if (mode === "wallet") {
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
        "Только USDT. Минимальный principal — $40 без комиссии; комиссия 20 USDT. Получатель должен зарегистрироваться в Nori.";
  }
  void refreshFeeHint();
}

async function refreshFeeHint() {
  const fee = $("sendFeeHint");
  if (!fee) return;
  const mode = state.sendMode === "wallet" ? "wallet" : "user";
  const symbol = state.sendSymbol || "выбранного актива";
  const network =
    NET_LABEL[state.sendNetwork] || state.sendNetwork || "выбранной сети";
  fee.classList.add("fee-hint--mint");
  fee.textContent = mode === "wallet"
    ? `Комиссия и доступность ${symbol} в сети ${network} будут указаны в квоте. Квота не отправляет транзакцию; исполнение отключено.`
    : "Комиссия и минимальная сумма внутреннего перевода будут указаны в квоте. Квота не выполняет перевод.";
}

async function doSend() {
  if (!state.walletId) return toast(state.walletMessage);
  if (!networksForSymbol(state.sendSymbol).some(
    (network) => network.network_key === state.sendNetwork
  )) {
    return toast("Выберите сеть, поддерживаемую этим кошельком.");
  }
  const request = quoteIntent();
  if (!request.amount || !(request.recipient_address || request.recipient_username)) {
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
    if (!state.userId || !Number.isInteger(state.walletId) || state.walletId <= 0) {
      throw new Error("Не удалось определить пользователя или кошелёк. Обнови приложение.");
    }
    const storageKey = pendingQuoteKey(state.userId);
    const stored = localStorage.getItem(storageKey);
    let pending = stored ? JSON.parse(stored) : null;
    if (pending && !sameQuoteIntent(pending.request, request)) {
      throw new Error(
        "У тебя уже есть сохранённая квота. Открой её или нажми «Новая квота» перед изменением параметров."
      );
    }
    if (!pending) {
      pending = {
        request,
        idempotency_key: createIdempotencyKey(),
        quote_id: null,
      };
      localStorage.setItem(storageKey, JSON.stringify(pending));
    }
    let quote;
    if (pending.quote_id) {
      quote = await fetchStoredQuote(pending.quote_id);
    } else {
      const { response, data } = await fetchMiniAppJson("/transfer-quotes", {
        method: "POST",
        headers: headers(true),
        body: JSON.stringify({
          ...pending.request,
          idempotency_key: pending.idempotency_key,
        }),
      });
      quote = data;
      if (!response.ok) {
        if ([400, 403, 404, 422].includes(response.status)) {
          localStorage.removeItem(storageKey);
        }
        throw miniAppResponseError(response, data);
      }
      if (typeof quote.quote_id !== "string") {
        throw new Error("Сервер не вернул идентификатор квоты");
      }
      pending.quote_id = quote.quote_id;
      localStorage.setItem(storageKey, JSON.stringify(pending));
    }
    if (
      pending.request.operation_type === "withdrawal" &&
      pending.request.network_key === "tron_mainnet" &&
      quote.status === "quoted"
    ) {
      const { response, data } = await fetchMiniAppJson(
        `/tron-withdrawal-quotes/${encodeURIComponent(quote.quote_id)}/prepare`,
        { method: "POST", headers: headers() },
      );
      if (!response.ok) throw miniAppResponseError(response, data);
      quote = {
        ...data.quote,
        withdrawal_status: data.status,
      };
    }
    renderQuoteReview(quote);
  } catch (e) {
    haptic("error");
    toast(miniAppErrorMessage(e, e.message || "Не удалось создать квоту"));
  } finally {
    if (btn) btn.disabled = false;
    tg?.MainButton?.hideProgress?.();
  }
}

async function doConfirmTransfer() {
  if (!state.userId || !state.activeQuoteId || state.confirmingTransfer) return;
  const storageKey = pendingQuoteKey(state.userId);
  let pending;
  try {
    pending = JSON.parse(localStorage.getItem(storageKey) || "null");
  } catch (_) {
    return toast("Не удалось восстановить ключ идемпотентности квоты.");
  }
  if (
    !pending ||
    pending.quote_id !== state.activeQuoteId ||
    typeof pending.idempotency_key !== "string"
  ) {
    return toast("Сохранённая квота не совпадает. Создай новую квоту.");
  }

  const button = $("btnConfirmTransfer");
  state.confirmingTransfer = true;
  if (button) button.disabled = true;
  tg?.MainButton?.showProgress?.();
  try {
    const tronWithdrawal =
      pending.request.operation_type === "withdrawal" &&
      pending.request.network_key === "tron_mainnet";
    const confirmPath = tronWithdrawal
      ? `/tron-withdrawal-quotes/${encodeURIComponent(state.activeQuoteId)}/confirm`
      : `/transfer-quotes/${encodeURIComponent(state.activeQuoteId)}/confirm`;
    const withdrawalPin = tronWithdrawal
      ? window.prompt("Введите PIN для подтверждения вывода")
      : null;
    if (tronWithdrawal && !withdrawalPin) {
      throw new Error("Для вывода требуется PIN.");
    }
    const { response, data } = await fetchMiniAppJson(
      confirmPath,
      {
        method: "POST",
        headers: headers(true),
        body: JSON.stringify(
          tronWithdrawal
            ? { confirm: true, pin: withdrawalPin }
            : { idempotency_key: pending.idempotency_key }
        ),
      }
    );
    if (!response.ok) {
      if (response.status === 503) {
        throw new Error(
          tronWithdrawal
            ? "Выводы TRON Mainnet отключены: резервирование, подпись и отправка заблокированы."
            : "Исполнение заблокировано глобальным финансовым шлюзом приложения."
        );
      }
      throw new Error(data.detail || "Не удалось подтвердить внутренний перевод");
    }
    if (tronWithdrawal) {
      const quote = await fetchStoredQuote(state.activeQuoteId);
      renderQuoteReview(quote);
      if (quote.execution_status === "pending_review") {
        localStorage.removeItem(storageKey);
        toast("Вывод TRON передан администратору; средства зарезервированы, транзакция не отправлена.");
        return;
      }
      throw new Error(
        "Транзакция не отправлена. Запрос вывода остаётся на проверке."
      );
    }
    const quote = await fetchStoredQuote(state.activeQuoteId);
    renderQuoteReview(quote);
    if (quote.execution_status === "pending_review") {
      localStorage.removeItem(storageKey);
      toast("Вывод передан администратору; средства зарезервированы, транзакция не отправлена.");
      return;
    }
    if (quote.execution_status === "completed") {
      localStorage.removeItem(storageKey);
      haptic("success");
      await loadWallet();
      await loadHistory();
      toast("Внутренний перевод зачислен");
    } else {
      throw new Error("Сервер не подтвердил завершённое зачисление");
    }
  } catch (error) {
    haptic("error");
    try {
      const quote = await fetchStoredQuote(state.activeQuoteId);
      renderQuoteReview(quote);
      if (quote.execution_status === "pending_review") {
        localStorage.removeItem(storageKey);
        toast("Вывод передан администратору; средства зарезервированы, транзакция не отправлена.");
        return;
      }
      if (quote.execution_status === "completed") {
        localStorage.removeItem(storageKey);
        haptic("success");
        await loadWallet();
        await loadHistory();
        toast("Внутренний перевод зачислен");
        return;
      }
      if (["failed", "manual_review"].includes(quote.execution_status)) {
        localStorage.removeItem(storageKey);
      }
    } catch (_) {
      // Keep the durable local idempotency key for safe retry after a transient error.
    }
    toast(miniAppErrorMessage(error, error.message || "Не удалось подтвердить перевод"));
  } finally {
    state.confirmingTransfer = false;
    if (button) button.disabled = false;
    tg?.MainButton?.hideProgress?.();
  }
}

function startNewQuote() {
  if (state.userId) localStorage.removeItem(pendingQuoteKey(state.userId));
  state.activeQuoteId = null;
  $("quoteReview")?.classList.add("hidden");
  $("btnNewQuote")?.classList.add("hidden");
  $("sendForm")?.classList.remove("hidden");
  $("sendModeTabs")?.classList.remove("hidden");
  if (state.view === "send") setMainButton("send");
}

async function doCreateCheck() {
  if (!state.walletId) return toast(state.walletMessage);
  const route = checkRoute();
  if (!route.symbol || !route.network_key) {
    return toast("Для выбранного кошелька нет доступного маршрута.");
  }
  const amount = ($("checkAmount").value || "").trim() || "10";
  const btn = $("btnCreateCheck");
  btn.disabled = true;
  tg?.MainButton?.showProgress?.();
  try {
    const { response, data } = await fetchMiniAppJson("/miniapp/api/checks", {
      method: "POST",
      headers: headers(true),
      body: JSON.stringify({
        wallet_id: state.walletId,
        amount,
        symbol: route.symbol,
        network_key: route.network_key,
      }),
    });
    if (!response.ok) throw miniAppResponseError(response, data);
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
    toast(miniAppErrorMessage(e, e.message || "Не удалось создать чек"));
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
    const { response, data } = await fetchMiniAppJson(
      `/miniapp/api/checks/${encodeURIComponent(code)}/cancel`,
      {
        method: "POST",
        headers: headers(),
      },
    );
    if (!response.ok) throw miniAppResponseError(response, data);
    haptic("success");
    toast("Чек отменён");
    await loadChecks();
    await loadWallet();
  } catch (e) {
    haptic("error");
    toast(miniAppErrorMessage(e, e.message || "Не удалось отменить чек"));
  }
}

function wireMiniApp() {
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
    void restorePendingQuote();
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
  $("btnConfirmTransfer").onclick = doConfirmTransfer;
  $("btnNewQuote").onclick = startNewQuote;
  $("btnCreateCheck").onclick = doCreateCheck;
  $("btnReloadChecks").onclick = () => {
    haptic("light");
    loadChecks();
  };
  $("btnReloadHistory").onclick = () => {
    haptic("light");
    loadHistory();
  };
  document.querySelectorAll("[data-history-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      state.historyFilter =
        button.dataset.historyFilter === "deposit"
          ? "deposit"
          : button.dataset.historyFilter === "withdrawal"
            ? "withdrawal"
            : "all";
      document.querySelectorAll("[data-history-filter]").forEach((item) => {
        item.classList.toggle(
          "active",
          item.dataset.historyFilter === state.historyFilter,
        );
      });
      void loadHistory();
      haptic("light");
    });
  });
  $("btnReloadWallets").onclick = () => {
    haptic("light");
    void loadWalletManagement();
  };
  $("btnCreateWallet").onclick = () => void createWallet();
  $("btnSendMax").onclick = () => {
    const bal = availableAmount(state.sendSymbol, state.sendNetwork);
    if (bal > 0) $("sendAmount").value = String(bal);
    else toast(`Нет ${state.sendSymbol} в этой сети`);
  };
  $("btnCheckMax").onclick = () => {
    const route = checkRoute();
    const bal = usdtBalance();
    if (bal > 0) $("checkAmount").value = String(bal);
    else toast(route.symbol ? `Нет ${route.symbol} в сети ${route.network}` : "Нет доступного актива");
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
  document.querySelectorAll(".quick [data-amt]").forEach((button) => {
    button.onclick = () => {
      $("sendAmount").value = button.dataset.amt;
      haptic("light");
    };
  });
  document.querySelectorAll(".quick [data-check]").forEach((button) => {
    button.onclick = () => {
      $("checkAmount").value = button.dataset.check;
      haptic("light");
    };
  });
}

function showMiniAppStartupError(error) {
  const message = "Mini App не удалось запустить. Обновите страницу.";
  console.error("Mini App startup failed", {
    name: error?.name || "UnknownError",
    message: error instanceof Error ? error.message : "Non-Error exception",
  });
  const subtitle = $("subtitle");
  const live = $("pillLive");
  const assets = $("assets");
  if (subtitle) subtitle.textContent = message;
  if (live) live.textContent = "ошибка";
  if (assets) showMiniAppMessage(assets, message);
  window.__NORIX_APP_STARTED = true;
  clearTimeout(window.__NORIX_APP_BOOT_TIMEOUT);
}

let startupWalletLoadStarted = false;

function loadWalletWhenTelegramReady() {
  if (!telegramInitData()) {
    const sdkStatus = window.__NORIX_TELEGRAM_SDK_STATUS;
    if (sdkStatus && sdkStatus !== "loading") {
      showMiniAppStartupError(missingInitDataError());
    }
    return;
  }
  if (startupWalletLoadStarted) return;
  startupWalletLoadStarted = true;
  void loadWallet().catch(showMiniAppStartupError);
}

window.addEventListener("norix:telegram-sdk-status", () => {
  try {
    initializeTelegramWebApp();
    if (telegramInitData()) {
      try {
        setMainButton(state.view);
      } catch (error) {
        console.error("Mini App main button initialization failed", {
          name: error?.name || "UnknownError",
        });
      }
    }
    loadWalletWhenTelegramReady();
  } catch (error) {
    showMiniAppStartupError(error);
  }
});

function startMiniApp() {
  try {
    initializeTelegramWebApp();
    wireMiniApp();
    try {
      setMainButton("home");
    } catch (error) {
      console.error("Mini App main button initialization failed", {
        name: error?.name || "UnknownError",
      });
    }
    window.__NORIX_APP_STARTED = true;
    clearTimeout(window.__NORIX_APP_BOOT_TIMEOUT);
    loadWalletWhenTelegramReady();
  } catch (error) {
    showMiniAppStartupError(error);
  }
}

startMiniApp();
