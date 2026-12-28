const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const bootstrapSource = fs.readFileSync(
  path.join(root, "app", "miniapp", "telegram-bootstrap.js"),
  "utf8",
);
const appSource = fs.readFileSync(
  path.join(root, "app", "miniapp", "app.js"),
  "utf8",
);
const walletCreationStorageKeyStart = appSource.indexOf(
  "function walletCreationStorageKey()",
);
const walletCreationStorageKeyEnd = appSource.indexOf(
  "\nfunction parsePendingWalletCreation",
  walletCreationStorageKeyStart,
);
const walletCreationStorageKeySource = appSource.slice(
  walletCreationStorageKeyStart,
  walletCreationStorageKeyEnd,
);
const indexSource = fs.readFileSync(
  path.join(root, "app", "miniapp", "index.html"),
  "utf8",
);
const quoteReviewStart = appSource.indexOf("function renderQuoteReview(quote)");
const quoteReviewEnd = appSource.indexOf(
  "\nasync function fetchStoredQuote",
  quoteReviewStart,
);
const quoteReviewSource = appSource.slice(quoteReviewStart, quoteReviewEnd);
const historyStart = appSource.indexOf("async function loadHistory()");
const historyEnd = appSource.indexOf("\nasync function copyAddr", historyStart);
const historySource = appSource.slice(historyStart, historyEnd);
const escapeHtmlStart = appSource.indexOf("function escapeHtml(");
const escapeHtmlEnd = appSource.indexOf("\nconst ASSET_CLASS", escapeHtmlStart);
const escapeHtmlSource = appSource.slice(escapeHtmlStart, escapeHtmlEnd);
const errorHelpersStart = appSource.indexOf("function miniAppResponseError");
const errorHelpersEnd = appSource.indexOf("\nfunction showMiniAppMessage", errorHelpersStart);
const errorHelpersSource = appSource.slice(errorHelpersStart, errorHelpersEnd);

test("Mini App exposes wallet management and history filters", () => {
  assert.match(indexSource, /data-go="wallets"/);
  assert.match(indexSource, /data-history-filter="deposit"/);
  assert.match(indexSource, /data-history-filter="withdrawal"/);
  assert.match(appSource, /pillNetworks/);
});

test("Mini App viewport allows accessible zoom on mobile", () => {
  const viewport = indexSource.match(/<meta\s+name="viewport"\s+content="([^"]+)"/i);
  assert.ok(viewport);
  assert.doesNotMatch(viewport[1], /user-scalable\s*=\s*no|maximum-scale\s*=\s*1/i);
});

function makeQuoteReviewContext() {
  const classes = new Set(["hidden"]);
  const status = { textContent: "" };
  const button = {
    classList: {
      toggle(name, enabled) {
        if (enabled) classes.add(name);
        else classes.delete(name);
      },
    },
    disabled: false,
    textContent: "",
  };
  const ordinaryElement = () => ({
    append() {},
    appendChild() {},
    classList: {
      add() {},
      remove() {},
    },
    replaceChildren() {},
    textContent: "",
  });
  const elements = {
    quoteReview: ordinaryElement(),
    quoteReviewDetails: ordinaryElement(),
    quoteReviewStatus: status,
    btnConfirmTransfer: button,
    sendForm: ordinaryElement(),
    sendModeTabs: ordinaryElement(),
    btnNewQuote: ordinaryElement(),
  };
  const context = {
    $: (id) => elements[id],
    state: { confirmingTransfer: false, activeQuoteId: null },
    document: {
      createElement: ordinaryElement,
      createTextNode: (text) => text,
    },
    tg: null,
  };
  vm.runInNewContext(quoteReviewSource, context);
  return { context, classes, status, button };
}

test("Reviewed EVM and Solana quotes can only be submitted for admin review", () => {
  const { context, classes, status, button } = makeQuoteReviewContext();
  const quote = {
    quote_id: "quote-123",
    operation_type: "withdrawal",
    review_required: true,
    execution_status: null,
    status: "quoted",
    network: "ethereum",
    asset: "USDT",
    recipient: { type: "address", address: "0xrecipient" },
    amount: "50",
    recipient_amount: "50",
    platform_fee: { amount: "1.5", asset: "USDT", usd: "1.5" },
    network_fee: { amount: "0.001", asset: "ETH", usd: "2" },
    total_cost_usd: "53.5",
    expires_at: "2026-01-02T00:00:00Z",
    policy_version: "test",
    total_debit_by_asset: [],
  };

  context.renderQuoteReview(quote);

  assert.equal(classes.has("hidden"), false);
  assert.equal(button.textContent, "Submit for admin review");
  assert.match(status.textContent, /no transaction is broadcast/i);
  assert.equal(context.state.activeQuoteId, "quote-123");

  context.renderQuoteReview({
    ...quote,
    status: "confirmed",
    execution_status: "pending_review",
  });

  assert.equal(classes.has("hidden"), true);
  assert.equal(context.state.activeQuoteId, null);
});

test("TRON quote review displays uncertain persisted state without allowing retry", () => {
  const { context, classes, status } = makeQuoteReviewContext();
  context.renderQuoteReview({
    quote_id: "tron-quote-123",
    operation_type: "withdrawal",
    review_required: true,
    execution_status: "manual_review",
    withdrawal_status: "UNCERTAIN",
    status: "confirmed",
    network: "tron_mainnet",
    asset: "TRX",
    recipient: { type: "address", address: "TRecipient" },
    amount: "1",
    recipient_amount: "1",
    platform_fee: { amount: "0", asset: "TRX", usd: "0" },
    network_fee: { amount: "0.1", asset: "TRX", usd: "0.1" },
    total_cost_usd: "0.1",
    expires_at: "2026-01-02T00:00:00Z",
    policy_version: "test",
    total_debit_by_asset: [],
  });

  assert.match(status.textContent, /outcome is uncertain/i);
  assert.match(status.textContent, /do not retry/i);
  assert.equal(classes.has("hidden"), true);
  assert.equal(context.state.activeQuoteId, null);
});

function makeHistoryContext(fetchMiniAppJson) {
  const attributes = {};
  const writes = [];
  const box = {
    textContent: "",
    setAttribute(name, value) {
      attributes[name] = value;
    },
    get innerHTML() {
      return this._innerHTML;
    },
    set innerHTML(value) {
      this._innerHTML = value;
      writes.push(value);
    },
  };
  const context = {
    window: { __NORIX_TELEGRAM_SDK_STATUS: "ready" },
    $: () => box,
    state: { history: [], historyFilter: "all" },
    fetchMiniAppJson,
    fmtAmt: String,
    showMiniAppMessage(target, message) {
      target.textContent = message;
      target.innerHTML = message;
    },
    console: { error() {} },
  };
  vm.runInNewContext(escapeHtmlSource, context);
  vm.runInNewContext(errorHelpersSource, context);
  vm.runInNewContext(historySource, context);
  return { context, box, attributes, writes };
}

test("Telegram SDK loading is asynchronous and has a finite timeout", () => {
  const timers = new Map();
  const events = [];
  const scripts = [];
  let nextTimerId = 0;
  const window = {
    setTimeout(callback, delay) {
      const id = ++nextTimerId;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    dispatchEvent(event) {
      events.push(event.type);
    },
    location: { reload() {} },
  };
  const document = {
    createElement(tag) {
      return { tag };
    },
    head: {
      append(script) {
        scripts.push(script);
      },
    },
    getElementById() {
      return null;
    },
  };
  const context = {
    window,
    document,
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
    console: { error() {} },
  };

  vm.runInNewContext(bootstrapSource, context);

  assert.equal(scripts.length, 1);
  assert.equal(scripts[0].async, true);
  assert.equal(window.__NORIX_TELEGRAM_SDK_STATUS, "loading");
  const sdkTimer = [...timers.values()].find((timer) => timer.delay === 3000);
  assert.ok(sdkTimer);
  sdkTimer.callback();
  assert.equal(window.__NORIX_TELEGRAM_SDK_STATUS, "timeout");
  assert.deepEqual(events, ["norix:telegram-sdk-status"]);

  window.Telegram = { WebApp: {} };
  scripts[0].onload();
  assert.equal(window.__NORIX_TELEGRAM_SDK_STATUS, "ready");
  assert.deepEqual(events, [
    "norix:telegram-sdk-status",
    "norix:telegram-sdk-status",
  ]);
});

test("Telegram SDK load failure publishes an explicit error state", () => {
  const scripts = [];
  const events = [];
  const window = {
    setTimeout() {
      return 1;
    },
    clearTimeout() {},
    dispatchEvent(event) {
      events.push(event.type);
    },
    location: { reload() {} },
  };
  const context = {
    window,
    document: {
      createElement(tag) {
        return { tag };
      },
      head: {
        append(script) {
          scripts.push(script);
        },
      },
      getElementById() {
        return null;
      },
    },
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
    console: { error() {} },
  };

  vm.runInNewContext(bootstrapSource, context);
  scripts[0].onerror();

  assert.equal(window.__NORIX_TELEGRAM_SDK_STATUS, "error");
  assert.deepEqual(events, ["norix:telegram-sdk-status"]);
});

test("Telegram initialization errors are logged without aborting startup", () => {
  const errors = [];
  const context = {
    window: {
      Telegram: {
        WebApp: {
          ready() {
            throw new Error("ready failed");
          },
        },
      },
      addEventListener() {},
    },
    document: {
      documentElement: { style: {} },
      body: { style: {} },
    },
    console: {
      error(...args) {
        errors.push(args);
      },
    },
  };
  const initSource = appSource.slice(
    0,
    appSource.indexOf("function paintAccountingBalances"),
  );
  vm.runInNewContext(initSource, context);
  const initialized = vm.runInNewContext(
    "initializeTelegramWebApp()",
    context,
  );

  assert.equal(initialized, true);
  assert.equal(errors.length, 1);
  assert.equal(errors[0][0], "Telegram WebApp method failed");
});

test("global JavaScript errors and rejections are logged", () => {
  const errors = [];
  const listeners = {};
  const context = {
    window: {
      addEventListener(type, callback) {
        listeners[type] = callback;
      },
    },
    console: {
      error(...args) {
        errors.push(args);
      },
    },
  };
  const initSource = appSource.slice(
    0,
    appSource.indexOf("function paintAccountingBalances"),
  );
  vm.runInNewContext(initSource, context);

  listeners.error({
    message: "runtime failed",
    filename: "app.js",
    lineno: 12,
    colno: 4,
  });
  listeners.unhandledrejection({ reason: new Error("promise failed") });

  assert.equal(errors.length, 2);
  assert.equal(errors[0][0], "Mini App JavaScript error");
  assert.equal(errors[1][0], "Mini App unhandled promise rejection");
});

test("API calls without Telegram initData fail closed before fetch", async () => {
  let fetchCount = 0;
  const context = {
    window: { Telegram: { WebApp: { initData: "" } } },
    fetch() {
      fetchCount += 1;
    },
    AbortController,
    setTimeout,
    clearTimeout,
  };
  const helperStart = appSource.indexOf("function headers(json = false)");
  const helperEnd = appSource.indexOf("\nfunction miniAppResponseError", helperStart);
  vm.runInNewContext(
    `let tg = null;\n${appSource.slice(helperStart, helperEnd)}`,
    context,
  );

  await assert.rejects(
    context.fetchMiniAppJson("/miniapp/api/wallet"),
    (error) => error.code === "missing_init_data",
  );
  assert.equal(fetchCount, 0);
});

test("API response body reads are aborted by the request timeout", async () => {
  const context = {
    window: { Telegram: { WebApp: { initData: "present" } } },
    AbortController,
    setTimeout(callback) {
      callback();
      return 1;
    },
    clearTimeout() {},
    fetch(_path, options) {
      assert.equal(options.signal.aborted, true);
      const error = new Error("aborted");
      error.name = "AbortError";
      return Promise.reject(error);
    },
  };
  const helperStart = appSource.indexOf("function headers(json = false)");
  const helperEnd = appSource.indexOf("\nfunction miniAppResponseError", helperStart);
  vm.runInNewContext(
    `let tg = null;\n${appSource.slice(helperStart, helperEnd)}`,
    context,
  );

  await assert.rejects(
    context.fetchMiniAppJson("/miniapp/api/wallet"),
    (error) => error.name === "AbortError",
  );
});

test("authentication errors are distinct from transport errors", () => {
  const context = {
    window: { __NORIX_TELEGRAM_SDK_STATUS: "ready" },
  };
  const helperStart = appSource.indexOf("function miniAppResponseError");
  const helperEnd = appSource.indexOf("\nfunction showMiniAppMessage", helperStart);
  vm.runInNewContext(appSource.slice(helperStart, helperEnd), context);

  assert.match(
    context.miniAppErrorMessage({ status: 401 }, "fallback"),
    /Сессия Telegram истекла/,
  );
  assert.match(
    context.miniAppErrorMessage({ status: 403 }, "fallback"),
    /Нет доступа/,
  );
  assert.match(
    context.miniAppErrorMessage({ name: "AbortError" }, "fallback"),
    /долго не отвечает/,
  );
});

test("missing wallet selection renders its explicit empty state", () => {
  const box = {
    textContent: "",
    children: [],
    append(child) {
      this.children.push(child);
    },
  };
  const context = {
    state: {
      rows: [],
      walletId: null,
      walletMessage: "Выберите существующий кошелёк в Telegram.",
    },
    hideZero: true,
    $: () => box,
    document: {
      createElement() {
        return {};
      },
    },
  };
  const start = appSource.indexOf("function paintAssets()");
  const end = appSource.indexOf("\nfunction networksForSymbol", start);
  vm.runInNewContext(appSource.slice(start, end), context);
  context.paintAssets();

  assert.equal(box.children.length, 1);
  assert.equal(box.children[0].textContent, context.state.walletMessage);
});

test("receive view displays and copies the full wallet address", async () => {
  const address = "0x1234567890abcdef1234567890abcdef12345678";
  const copied = [];
  const elements = {
    recvMeta: { textContent: "" },
    recvAddr: { dataset: {}, textContent: "", removeAttribute() {} },
    recvResult: { classList: { remove() {} } },
    recvWarn: { textContent: "" },
    recvQrImg: {
      dataset: {},
      classList: { add() {}, remove() {} },
      removeAttribute() {},
    },
  };
  const context = {
    state: {
      recvSymbol: "ETH",
      recvNetwork: "ethereum",
      addresses: { ethereum: address },
      walletId: 7,
      walletMessage: "",
    },
    NET_LABEL: { ethereum: "Ethereum Sepolia" },
    $: (id) => elements[id],
    networksForSymbol: () => [
      { network_key: "ethereum", network: "Ethereum Sepolia" },
    ],
    pickDefaultNetwork: () => "ethereum",
    paintRecvNets() {},
    addressForNetwork: () => address,
    fetchMiniAppBlob: async () => ({
      response: { ok: true },
      data: {},
    }),
    miniAppResponseError: () => new Error("QR request failed"),
    URL: { createObjectURL: () => "blob:qr", revokeObjectURL() {} },
    navigator: {
      clipboard: {
        async writeText(value) {
          copied.push(value);
        },
      },
    },
    haptic() {},
    toast() {},
  };
  const receiveStart = appSource.indexOf("function showReceive()");
  const receiveEnd = appSource.indexOf("\nfunction botUsername", receiveStart);
  const copyStart = appSource.indexOf("\nasync function copyAddr", receiveEnd);
  const copyEnd = appSource.indexOf("\nasync function shareAddr", copyStart);
  vm.runInNewContext(
    appSource.slice(receiveStart, receiveEnd) +
      appSource.slice(copyStart, copyEnd),
    context,
  );

  context.showReceive();
  await context.copyAddr();

  assert.equal(elements.recvAddr.textContent, address);
  assert.equal(elements.recvAddr.dataset.full, address);
  assert.deepEqual(copied, [address]);
});

test("wallet creation ignores a second tap while the first request is pending", async () => {
  const elements = {
    walletCreateRoute: { value: "eth_sepolia:21" },
    walletCreateName: { value: "Sepolia savings" },
  };
  const storage = new Map();
  const requests = [];
  let resolveRequest;
  const pendingResponse = new Promise((resolve) => {
    resolveRequest = resolve;
  });
  const context = {
    state: {
      userId: "123",
      walletOptions: [],
      creatingWallet: false,
      pendingWalletCreation: null,
    },
    $: (id) => elements[id],
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    createIdempotencyKey: () => "one-request-key",
    fetchMiniAppJson: (path, options) => {
      requests.push({ path, options });
      return pendingResponse;
    },
    headers: () => ({}),
    paintWalletOptions() {},
    loadWallet: async () => {},
    loadWalletManagement: async () => {},
    miniAppResponseError: () => new Error("create failed"),
    miniAppErrorMessage: (error) => error.message,
    toast() {},
  };
  vm.runInNewContext(walletCreationStorageKeySource, context);
  const start = appSource.indexOf("async function createWallet()");
  const end = appSource.indexOf("\nasync function loadWallet()", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  const first = context.createWallet();
  const second = context.createWallet();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, "/wallets");
  assert.deepEqual(JSON.parse(requests[0].options.body), {
    name: "Sepolia savings",
    network_key: "eth_sepolia",
    asset_token_id: 21,
    idempotency_key: "one-request-key",
  });
  assert.deepEqual(
    JSON.parse(storage.get("norix:miniapp:pending-wallet:123")),
    {
      intent: {
        name: "Sepolia savings",
        network_key: "eth_sepolia",
        asset_token_id: 21,
      },
      idempotency_key: "one-request-key",
    },
  );

  resolveRequest({ response: { ok: true }, data: { id: 8 } });
  await Promise.all([first, second]);
  assert.equal(storage.size, 0);
});

test("wallet creation retry reuses its idempotency key after a network error", async () => {
  const elements = {
    walletCreateRoute: { value: "eth_sepolia:21" },
    walletCreateName: { value: "" },
  };
  const storage = new Map();
  const requestBodies = [];
  let attempt = 0;
  const context = {
    state: {
      userId: "123",
      walletOptions: [],
      creatingWallet: false,
      pendingWalletCreation: null,
    },
    $: (id) => elements[id],
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    createIdempotencyKey: () => "retry-request-key",
    fetchMiniAppJson: (_path, options) => {
      requestBodies.push(JSON.parse(options.body));
      attempt += 1;
      if (attempt === 1) return Promise.reject(new Error("network failed"));
      return Promise.resolve({ response: { ok: true }, data: { id: 8 } });
    },
    headers: () => ({}),
    paintWalletOptions() {},
    loadWallet: async () => {},
    loadWalletManagement: async () => {},
    miniAppResponseError: () => new Error("create failed"),
    miniAppErrorMessage: (error) => error.message,
    toast() {},
  };
  vm.runInNewContext(walletCreationStorageKeySource, context);
  const start = appSource.indexOf("async function createWallet()");
  const end = appSource.indexOf("\nasync function loadWallet()", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  await context.createWallet();
  assert.deepEqual(
    JSON.parse(storage.get("norix:miniapp:pending-wallet:123")),
    {
      intent: {
        name: null,
        network_key: "eth_sepolia",
        asset_token_id: 21,
      },
      idempotency_key: "retry-request-key",
    },
  );
  await context.createWallet();

  assert.equal(requestBodies.length, 2);
  assert.equal(
    requestBodies[0].idempotency_key,
    requestBodies[1].idempotency_key,
  );
  assert.equal(storage.size, 0);
});

test("TRON withdrawal confirmation sends the withdrawal PIN", () => {
  assert.match(appSource, /window\.prompt\("Введите PIN для подтверждения вывода"\)/);
  assert.match(appSource, /\?\s*\{ confirm: true, pin: withdrawalPin \}/);
});

test("wallet creation does not send if idempotency storage fails", async () => {
  const elements = {
    walletCreateRoute: { value: "eth_sepolia:21" },
    walletCreateName: { value: "" },
  };
  let requests = 0;
  const messages = [];
  const context = {
    state: {
      userId: "123",
      walletOptions: [],
      creatingWallet: false,
      walletCreationBlocked: false,
      pendingWalletCreation: null,
    },
    $: (id) => elements[id],
    localStorage: {
      setItem() {
        throw new Error("storage unavailable");
      },
    },
    createIdempotencyKey: () => "storage-failure-key",
    fetchMiniAppJson: async () => {
      requests += 1;
    },
    paintWalletOptions() {},
    toast: (message) => messages.push(message),
    console: { error() {} },
  };
  vm.runInNewContext(walletCreationStorageKeySource, context);
  const start = appSource.indexOf("async function createWallet()");
  const end = appSource.indexOf("\nasync function loadWallet()", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  await context.createWallet();

  assert.equal(requests, 0);
  assert.equal(context.state.walletCreationBlocked, true);
  assert.equal(context.state.pendingWalletCreation, null);
  assert.deepEqual(messages, ["Не удалось сохранить защиту от повторного создания"]);
});

test("Mini App headline balance uses ledger total rather than on-chain total", async () => {
  const elements = {
    subtitle: { textContent: "" },
    pillLive: { textContent: "" },
    userHint: { textContent: "" },
    assets: { textContent: "" },
    selectedWallet: { textContent: "" },
  };
  const context = {
    state: {
      rows: [],
      accountingBalances: [],
      walletId: null,
    },
    window: {},
    tg: null,
    $: (id) => elements[id],
    fetchMiniAppJson: async () => ({
      response: { ok: true },
      data: {
        wallet_id: 7,
        wallet_name: "Sepolia savings",
        total_usd: "90",
        accounting_total_usd: "0",
        balances: [{ symbol: "ETH", amount: "0.03" }],
        accounting_balances: [],
        tron_deposits: [],
        addresses: {},
        asset_networks: {},
      },
    }),
    miniAppResponseError: () => new Error("request failed"),
    miniAppErrorMessage: (error) => error.message,
    paintBalance() {},
    paintAssets() {},
    paintAccountingBalances() {},
    paintTronDeposits() {},
    paintRecvAssets() {},
    paintSendForm() {},
    paintCheckAssetLabel() {},
    restorePendingQuote: async () => {},
    console: { error() {} },
  };
  const start = appSource.indexOf("async function loadWallet()");
  const end = appSource.indexOf("\nfunction paintTronDeposits", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  await context.loadWallet();

  assert.equal(context.state.total, 0);
  assert.equal(elements.selectedWallet.textContent, "Sepolia savings");
});

test("withdrawal fee hint does not promise a fixed USDT fee for other assets", async () => {
  const fee = {
    classList: { add() {} },
    textContent: "",
  };
  const context = {
    state: {
      sendMode: "wallet",
      sendSymbol: "ETH",
      sendNetwork: "eth_sepolia",
    },
    NET_LABEL: { eth_sepolia: "Ethereum Sepolia" },
    $: () => fee,
  };
  const start = appSource.indexOf("async function refreshFeeHint()");
  const end = appSource.indexOf("\nasync function doSend", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  await context.refreshFeeHint();

  assert.match(fee.textContent, /ETH/);
  assert.match(fee.textContent, /Ethereum Sepolia/);
  assert.doesNotMatch(fee.textContent, /20\.000000 USDT/);
});

test("disabled TRON deposits are not labeled as an available TRC-20 route", () => {
  const elements = {
    tronDepositTitle: { textContent: "" },
    tronDepositNotice: { textContent: "" },
    tronDepositItems: { replaceChildren() {}, append() {} },
  };
  const context = {
    state: {
      tronDepositEnabled: false,
      tronDeposits: [],
    },
    $: (id) => elements[id],
    document: {
      createElement() {
        return { textContent: "" };
      },
    },
  };
  const start = appSource.indexOf("function paintTronDeposits()");
  const end = appSource.indexOf("\nasync function loadChecks", start);
  vm.runInNewContext(appSource.slice(start, end), context);

  context.paintTronDeposits();

  assert.match(elements.tronDepositTitle.textContent, /депозиты отключены/);
  assert.doesNotMatch(elements.tronDepositTitle.textContent, /TRC-20/);
});

test("history loading ends in an explicit empty state", async () => {
  const { context, box, attributes, writes } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: { items: [] },
  }));

  await context.loadHistory();

  assert.match(writes[0], /skeleton/);
  assert.match(box.innerHTML, /Пока пусто/);
  assert.equal(attributes["aria-busy"], "false");
});

test("successful history response renders activity and clears loading", async () => {
  const { context, box, attributes, writes } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: {
      items: [
        {
          direction: "deposit",
          amount: "2.5",
          symbol: "USDT",
        },
        {
          direction: "withdrawal",
          amount: "1.25",
          symbol: "USDT",
        },
      ],
    },
  }));

  await context.loadHistory();

  assert.match(writes[0], /skeleton/);
  assert.match(box.innerHTML, /Пополнение/);
  assert.match(box.innerHTML, /\+2\.5 USDT/);
  assert.match(box.innerHTML, /Вывод/);
  assert.match(box.innerHTML, /−1\.25 USDT/);
  assert.equal(attributes["aria-busy"], "false");

  context.state.historyFilter = "deposit";
  await context.loadHistory();
  assert.match(box.innerHTML, /Пополнение/);
  assert.doesNotMatch(box.innerHTML, /Вывод/);

  context.state.historyFilter = "withdrawal";
  await context.loadHistory();
  assert.match(box.innerHTML, /Вывод/);
  assert.doesNotMatch(box.innerHTML, /Пополнение/);
  assert.equal(attributes["aria-busy"], "false");
});

test("reviewed withdrawal history displays its current administrative status", async () => {
  const { context, box, attributes } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: {
      items: [
        {
          kind: "reviewed_withdrawal",
          direction: "withdrawal",
          amount: "40",
          symbol: "USDT",
          network: "Sepolia",
          status: "pending_review",
        },
      ],
    },
  }));
  context.state.historyFilter = "withdrawal";

  await context.loadHistory();

  assert.match(box.innerHTML, /Внешний вывод/);
  assert.match(box.innerHTML, /Sepolia/);
  assert.match(box.innerHTML, /ожидает проверки/);
  assert.equal(attributes["aria-busy"], "false");
});

test("TRON withdrawal history displays uncertain state without inviting a retry", async () => {
  const { context, box } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: {
      items: [
        {
          kind: "reviewed_withdrawal",
          direction: "withdrawal",
          amount: "1",
          symbol: "TRX",
          network: "TRON Mainnet",
          status: "uncertain",
          withdrawal_status: "UNCERTAIN",
        },
      ],
    },
  }));
  context.state.historyFilter = "withdrawal";

  await context.loadHistory();

  assert.match(box.innerHTML, /проверяется · не отправляйте повторно/);
});

test("Mini App history labels ledger fees and uncertain transactions accurately", async () => {
  const { context, box } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: {
      items: [
        {
          kind: "ledger",
          direction: "out",
          status: "fee",
          amount: "1",
          symbol: "USDT",
        },
        {
          kind: "chain",
          direction: "withdrawal",
          status: "uncertain",
          amount: "40",
          symbol: "USDT",
        },
      ],
    },
  }));
  context.state.historyFilter = "all";

  await context.loadHistory();

  assert.match(box.innerHTML, /Комиссия/);
  assert.match(box.innerHTML, /проверяется · не отправляйте повторно/);
  assert.doesNotMatch(box.innerHTML, />uncertain</);
});

test("Mini App history escapes untrusted asset labels before rendering", async () => {
  const { context, box } = makeHistoryContext(async () => ({
    response: { ok: true },
    data: {
      items: [
        {
          kind: "chain",
          direction: "deposit",
          amount: "1",
          symbol: '<img src=x onerror="alert(1)">',
        },
      ],
    },
  }));

  await context.loadHistory();

  assert.match(box.innerHTML, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;/);
  assert.doesNotMatch(box.innerHTML, /<img src=x/);
});

test("history unauthorized and network failures replace skeleton with messages", async () => {
  const scenarios = [
    {
      fetch: async () => ({
        response: { ok: false, status: 401 },
        data: { detail: "Unauthorized" },
      }),
      expected: /Сессия Telegram истекла/,
    },
    {
      fetch: async () => {
        throw new Error("network unavailable");
      },
      expected: /Не удалось загрузить историю/,
    },
  ];

  for (const scenario of scenarios) {
    const { context, box, attributes, writes } = makeHistoryContext(scenario.fetch);
    await context.loadHistory();
    assert.match(writes[0], /skeleton/);
    assert.match(box.innerHTML, scenario.expected);
    assert.equal(attributes["aria-busy"], "false");
  }
});
