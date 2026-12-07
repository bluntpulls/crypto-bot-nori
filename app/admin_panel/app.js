const $ = (id) => document.getElementById(id);
let kind = "all";
let activeView = "dashboard";
let items = [];
let timer = null;
let loadSequence = 0;
let activeLoadController = null;
let feedOffset = 0;
const FEED_LIMIT = 80;
const MAX_FEED_OFFSET = 5000;

window.Telegram?.WebApp?.ready();

const isLoopbackHost = ["127.0.0.1", "localhost", "::1", "[::1]"].includes(
  window.location.hostname,
);

const KIND = {
  tx: "сеть",
  deposit: "депозит",
  withdrawal: "вывод",
  alert: "ошибка",
  ledger: "бот",
  check: "чек",
  invoice: "счёт",
};

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasStringFields(value, fields) {
  return fields.every((field) => typeof value[field] === "string");
}

function isNullableString(value) {
  return value === null || typeof value === "string";
}

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  const initData = window.Telegram?.WebApp?.initData;
  if (initData) headers["X-Telegram-Init-Data"] = initData;
  const res = await fetch(path, {
    credentials: "same-origin",
    ...opts,
    headers,
  });
  let data = null;
  try {
    data = await res.json();
  } catch (error) {
    if (error.name === "AbortError") throw error;
    if (res.ok) throw new Error("Сервер вернул некорректный ответ");
  }
  if (!res.ok) {
    const message = isRecord(data) && typeof data.detail === "string"
      ? data.detail
      : res.status === 401
        ? "Сессия истекла или отсутствует"
        : res.status === 403
          ? "Доступ запрещён"
          : "Ошибка запроса";
    const error = new Error(message);
    error.status = res.status;
    throw error;
  }
  if (!isRecord(data)) throw new Error("Сервер вернул некорректный ответ");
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
  $("sheetBody").replaceChildren();

  const badge = document.createElement("div");
  badge.className = "badge";
  badge.textContent = KIND[item.kind] || item.kind;
  const title = document.createElement("h2");
  title.textContent = item.title;
  const subtitle = document.createElement("p");
  subtitle.style.color = "#8ea099";
  subtitle.textContent = item.subtitle;
  const fields = document.createElement("div");
  fields.className = "kv";
  for (const field of item.fields) {
    const row = document.createElement("div");
    const key = document.createElement("small");
    key.textContent = field.k;
    const value = document.createElement("b");
    value.textContent = field.v;
    row.append(key, value);
    fields.append(row);
  }
  $("sheetBody").append(badge, title, subtitle, fields);
  if (
    item.kind === "withdrawal" &&
    item.can_review === true &&
    typeof item.review_quote_id === "string"
  ) {
    const actions = document.createElement("div");
    actions.className = "fee-actions";
    const submitDecision = async (decision) => {
      if (
        !window.confirm(
          decision === "approve"
            ? "Approve this TRON withdrawal for execution?"
            : "Reject this withdrawal and release its reservation?",
        )
      ) {
        return;
      }
      const button = actions.querySelector(`[data-decision="${decision}"]`);
      if (button) button.disabled = true;
      try {
        await api(
          `/panel/api/withdrawals/${encodeURIComponent(item.review_quote_id)}/${decision}`,
          { method: "POST", body: JSON.stringify({}) },
        );
        $("sheet").classList.add("hidden");
        await load();
      } catch (error) {
        paintNotice("Не удалось обработать вывод", error.message);
      } finally {
        if (button) button.disabled = false;
      }
    };
    const approve = document.createElement("button");
    approve.type = "button";
    approve.dataset.decision = "approve";
    approve.textContent = "Одобрить";
    approve.onclick = () => submitDecision("approve");
    const reject = document.createElement("button");
    reject.type = "button";
    reject.dataset.decision = "reject";
    reject.className = "ghost";
    reject.textContent = "Отклонить";
    reject.onclick = () => submitDecision("reject");
    actions.append(approve, reject);
    $("sheetBody").append(actions);
  }
  $("sheet").classList.remove("hidden");
}

function openPerson(person) {
  $("sheetBody").replaceChildren();

  const badge = document.createElement("div");
  badge.className = "badge";
  badge.textContent = "пользователь";
  const title = document.createElement("h2");
  title.textContent = person.username ? "@" + person.username : "id " + person.telegram_id;
  const subtitle = document.createElement("p");
  subtitle.style.color = "#8ea099";
  subtitle.textContent = "Telegram ID " + person.telegram_id;
  const fields = document.createElement("div");
  fields.className = "kv";

  const addField = (keyText, valueText) => {
    const row = document.createElement("div");
    const key = document.createElement("small");
    key.textContent = keyText;
    const value = document.createElement("b");
    value.textContent = valueText == null ? "—" : String(valueText);
    row.append(key, value);
    fields.append(row);
  };

  addField("Статус аккаунта", person.status);
  addField("Доступ Telegram", person.access_status);
  addField("Последняя активность", when(person.last_activity));

  $("sheetBody").append(badge, title, subtitle, fields);
  for (const wallet of person.wallets) {
    const heading = document.createElement("h3");
    heading.textContent = wallet.name + " #" + wallet.id + (wallet.selected ? " · выбран" : "");
    const walletFields = document.createElement("div");
    walletFields.className = "kv";
    const addWalletField = (keyText, valueText) => {
      const row = document.createElement("div");
      const key = document.createElement("small");
      key.textContent = keyText;
      const value = document.createElement("b");
      value.textContent = valueText == null ? "—" : String(valueText);
      row.append(key, value);
      walletFields.append(row);
    };

    addWalletField("Состояние", wallet.status + " · " + wallet.wallet_type);
    addWalletField("Баланс блокчейна", "не запрашивается этой панелью");
    const balances = wallet.balances.map(
      (balance) => `${balance.amount} ${balance.symbol} (${balance.network}, внутренний ledger)`,
    );
    addWalletField("Доступный баланс (ledger)", balances.join("; ") || "Нет проведённого баланса");
    for (const address of wallet.addresses) {
      addWalletField("Адрес · " + address.network, address.address);
    }
    $("sheetBody").append(heading, walletFields);
  }
  $("sheet").classList.remove("hidden");
}

function paintNotice(titleText, messageText, rows = [], onRetry = null) {
  $("stats").classList.add("hidden");
  $("people").classList.add("hidden");
  $("pager").classList.add("hidden");
  $("sheet").classList.add("hidden");
  $("sheetBody").replaceChildren();
  $("list").replaceChildren();
  const notice = document.createElement("section");
  notice.className = "notice";
  const title = document.createElement("h2");
  title.textContent = titleText;
  const message = document.createElement("p");
  message.textContent = messageText;
  notice.append(title, message);
  for (const row of rows) {
    const detail = document.createElement("p");
    detail.textContent = `${row.label}: ${row.value}`;
    notice.append(detail);
  }
  if (onRetry) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "ghost";
    retry.textContent = "Повторить";
    retry.onclick = onRetry;
    notice.append(retry);
  }
  $("list").append(notice);
}

function clearPanelContent() {
  items = [];
  $("stats").replaceChildren();
  $("people").replaceChildren();
  $("list").replaceChildren();
  $("pager").replaceChildren();
  $("sheet").classList.add("hidden");
  $("sheetBody").replaceChildren();
  $("stats").classList.add("hidden");
  $("people").classList.add("hidden");
  $("pager").classList.add("hidden");
}

function paintFees(data) {
  if (
    !isRecord(data) ||
    data.editable !== true ||
    !isRecord(data.limits) ||
    !hasStringFields(data.limits, [
      "maximum_percentage_rate",
      "maximum_service_fee_usd",
    ]) ||
    !["policies", "compatible_routes", "rules", "audit_events"].every(
      (key) => Array.isArray(data[key]) && data[key].every(isRecord),
    )
  ) {
    throw new Error("Сервер вернул некорректные данные комиссий");
  }
  paintNotice(
    "Управление комиссиями",
    `Правила применяются к новым котировкам вывода не-USDT активов. Лимит: ${data.limits.maximum_percentage_rate}% и $${data.limits.maximum_service_fee_usd}. Существующая комиссия $20 USDT и Mini App политика не меняются.`,
    data.policies.map((policy) => ({
      label: policy.source,
      value: policy.service_fee
        ? `${policy.service_fee}; ${policy.network_fee}`
        : `${policy.service_fee_usd} USD; ${policy.network_fee}`,
    })),
  );

  const list = $("list");
  const routes = data.compatible_routes;
  const rules = data.rules;
  const manager = document.createElement("section");
  manager.className = "fee-manager";
  const heading = document.createElement("h2");
  heading.textContent = "Правила для совместимых маршрутов";
  const note = document.createElement("p");
  note.textContent =
    "Комиссия = процент от проверенной USD-оценки + фиксированная сумма, затем ограничивается минимумом и максимумом. Для перевода комиссия конвертируется в USDT по свежему проверенному курсу. Деактивация не удаляет историю.";
  manager.append(heading, note);

  const form = document.createElement("form");
  form.className = "fee-form";
  const fields = document.createElement("div");
  fields.className = "fee-fields";
  const addControl = (labelText, control) => {
    const label = document.createElement("label");
    label.textContent = labelText;
    label.append(control);
    fields.append(label);
  };
  const routeSelect = document.createElement("select");
  routeSelect.required = true;
  const routePlaceholder = document.createElement("option");
  routePlaceholder.value = "";
  routePlaceholder.textContent = routes.length
    ? "Выберите сеть и актив"
    : "Нет совместимых маршрутов";
  routeSelect.append(routePlaceholder);
  for (const route of routes) {
    const option = document.createElement("option");
    option.value = `${route.network_id}:${route.asset_token_id}`;
    option.textContent = `${route.network} · ${route.asset}`;
    routeSelect.append(option);
  }
  addControl("Актив и сеть", routeSelect);

  const transactionType = document.createElement("select");
  const withdrawalType = document.createElement("option");
  withdrawalType.value = "withdrawal";
  withdrawalType.textContent = "Внешний вывод";
  transactionType.append(withdrawalType);
  addControl("Тип операции", transactionType);

  const input = (id, label, value, max, step) => {
    const node = document.createElement("input");
    node.id = id;
    node.type = "text";
    node.inputMode = "decimal";
    node.value = value;
    node.required = true;
    node.maxLength = 64;
    node.dataset.max = String(max);
    node.dataset.step = step;
    addControl(label, node);
    return node;
  };
  const percentage = input("feePct", "Процент", "0", 2, "0.000001");
  const fixed = input("feeFixed", "Фиксированная сумма (USD)", "0", 25, "0.000000000000000001");
  const minimum = input("feeMin", "Минимум (USD)", "0", 25, "0.000000000000000001");
  const maximum = input("feeMax", "Максимум (USD)", "25", 25, "0.000000000000000001");
  for (const node of [percentage, fixed, minimum, maximum]) {
    const validate = () => {
      const value = Number(node.value);
      if (!Number.isFinite(value) || value < 0 || value > Number(node.dataset.max)) {
        node.setCustomValidity(`Введите число от 0 до ${node.dataset.max}`);
      } else {
        node.setCustomValidity("");
      }
    };
    node.addEventListener("input", validate);
    node.addEventListener("change", validate);
  }
  const enabled = document.createElement("input");
  enabled.id = "feeEnabled";
  enabled.type = "checkbox";
  enabled.checked = true;
  addControl("Комиссия включена", enabled);
  const reason = document.createElement("input");
  reason.id = "feeReason";
  reason.type = "text";
  reason.maxLength = 500;
  addControl("Причина (необязательно)", reason);

  const actions = document.createElement("div");
  actions.className = "fee-actions";
  const save = document.createElement("button");
  save.type = "submit";
  save.textContent = "Создать правило";
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "ghost hidden";
  cancel.textContent = "Отменить редактирование";
  actions.append(save, cancel);
  const error = document.createElement("p");
  error.className = "fee-error";
  form.append(fields, actions, error);
  manager.append(form);

  let editingRule = null;
  let saving = false;
  const resetForm = () => {
    editingRule = null;
    form.reset();
    percentage.value = "0";
    fixed.value = "0";
    minimum.value = "0";
    maximum.value = "25";
    for (const node of [percentage, fixed, minimum, maximum]) {
      node.setCustomValidity("");
    }
    enabled.checked = true;
    routeSelect.disabled = false;
    transactionType.disabled = false;
    routeSelect.value = "";
    save.textContent = "Создать правило";
    cancel.classList.add("hidden");
    error.textContent = "";
  };
  cancel.onclick = resetForm;
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (saving || !form.reportValidity()) return;
    const percentValue = Number(percentage.value);
    const fixedValue = Number(fixed.value);
    const minimumValue = Number(minimum.value);
    const maximumValue = Number(maximum.value);
    if (
      ![percentValue, fixedValue, minimumValue, maximumValue].every(Number.isFinite)
      || fixedValue > maximumValue
      || minimumValue > maximumValue
    ) {
      error.textContent = "Проверьте значения: фиксированная сумма и минимум не должны превышать максимум.";
      return;
    }
    const payload = {
      percentage_rate: percentage.value,
      fixed_service_fee_usd: fixed.value,
      minimum_service_fee_usd: minimum.value,
      maximum_service_fee_usd: maximum.value,
      enabled: enabled.checked,
      reason: reason.value.trim() || null,
    };
    if (editingRule) {
      payload.transaction_type = editingRule.transaction_type;
    } else {
      const [networkId, assetTokenId] = routeSelect.value.split(":").map(Number);
      if (!networkId || !assetTokenId) {
        error.textContent = "Выберите совместимую сеть и актив.";
        return;
      }
      payload.network_id = networkId;
      payload.asset_token_id = assetTokenId;
      payload.transaction_type = transactionType.value;
    }
    saving = true;
    save.disabled = true;
    error.textContent = "";
    try {
      if (editingRule) {
        await api(`/panel/api/fees/${editingRule.id}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
      } else {
        await api("/panel/api/fees", {
          method: "POST",
          body: JSON.stringify(payload),
        });
      }
      await load();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      saving = false;
      save.disabled = false;
    }
  };

  const ruleList = document.createElement("div");
  ruleList.className = "fee-rule-list";
  for (const rule of rules) {
    const row = document.createElement("article");
    row.className = "fee-rule";
    const description = document.createElement("div");
    const title = document.createElement("b");
    title.textContent = `${rule.network} · ${rule.asset} · ${rule.transaction_type}`;
    const detail = document.createElement("p");
    detail.textContent =
      `${rule.percentage_rate}% + $${rule.fixed_service_fee_usd}; min $${rule.minimum_service_fee_usd}; max $${rule.maximum_service_fee_usd}; ${rule.enabled ? "включена" : "отключена"}; версия ${rule.version}; администратор ${rule.updated_by}`;
    description.append(title, detail);
    const edit = document.createElement("button");
    edit.type = "button";
    edit.textContent = "Изменить";
    edit.onclick = () => {
      editingRule = rule;
      routeSelect.value = `${rule.network_id}:${rule.asset_token_id}`;
      routeSelect.disabled = true;
      transactionType.value = rule.transaction_type;
      transactionType.disabled = true;
      percentage.value = rule.percentage_rate;
      fixed.value = rule.fixed_service_fee_usd;
      minimum.value = rule.minimum_service_fee_usd;
      maximum.value = rule.maximum_service_fee_usd;
      enabled.checked = rule.enabled;
      reason.value = "";
      save.textContent = "Сохранить версию";
      cancel.classList.remove("hidden");
      error.textContent = "";
      form.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    const deactivate = document.createElement("button");
    deactivate.type = "button";
    deactivate.className = "ghost";
    deactivate.textContent = "Отключить";
    deactivate.disabled = !rule.enabled;
    deactivate.onclick = async () => {
      if (saving || !window.confirm("Отключить правило? История останется сохранённой.")) return;
      saving = true;
      deactivate.disabled = true;
      try {
        await api(`/panel/api/fees/${rule.id}`, {
          method: "DELETE",
          body: JSON.stringify({ reason: null }),
        });
        await load();
      } catch (err) {
        error.textContent = err.message;
      } finally {
        saving = false;
      }
    };
    row.append(description, edit, deactivate);
    ruleList.append(row);
  }
  if (!rules.length) {
    const empty = document.createElement("p");
    empty.textContent = "Пока нет сохранённых правил.";
    ruleList.append(empty);
  }
  manager.append(ruleList);

  const auditHeading = document.createElement("h3");
  auditHeading.textContent = "История изменений";
  manager.append(auditHeading);
  const auditList = document.createElement("div");
  auditList.className = "fee-rule-list";
  for (const entry of data.audit_events) {
    const event = document.createElement("article");
    event.className = "fee-audit-event";
    const summary = document.createElement("p");
    const whenText = entry.created_at ? when(entry.created_at) : "";
    summary.textContent =
      `${whenText} · ${entry.action} · ${entry.network} · ${entry.asset} · admin ${entry.admin_telegram_id}${entry.reason ? ` · ${entry.reason}` : ""}`;
    const details = document.createElement("details");
    const detailsSummary = document.createElement("summary");
    detailsSummary.textContent = "Показать старые и новые значения";
    details.append(detailsSummary);
    for (const [label, configuration] of [
      ["До изменения", entry.old_configuration],
      ["После изменения", entry.new_configuration],
    ]) {
      const pre = document.createElement("pre");
      pre.textContent = `${label}\n${configuration ? JSON.stringify(configuration, null, 2) : "Правило создано"}`;
      details.append(pre);
    }
    event.append(summary, details);
    auditList.append(event);
  }
  if (!auditList.childNodes.length) {
    const empty = document.createElement("p");
    empty.textContent = "Изменения ещё не выполнялись.";
    auditList.append(empty);
  }
  manager.append(auditList);
  list.append(manager);
}

function paintStatus(data) {
  if (
    !isRecord(data) ||
    !hasStringFields(data, [
      "database",
      "network_mode",
      "tron_shasta_usdt",
      "financial_execution",
      "mainnet_broadcast",
      "rpc_connectivity",
    ]) ||
    !Number.isInteger(data.admin_telegram_id) ||
    !["pending_transactions", "failed_transactions", "backfill_addresses"]
      .every((field) => Number.isInteger(data[field]) && data[field] >= 0) ||
    !isRecord(data.adapter_status) ||
    !["evm", "solana", "tron_shasta", "tron_mainnet"].every(
      (field) => typeof data.adapter_status[field] === "string",
    )
  ) {
    throw new Error("Сервер вернул некорректный статус");
  }
  paintNotice("Состояние системы", "Панель не выполняет пробные RPC-запросы.", [
    { label: "База данных", value: data.database },
    { label: "Режим сети", value: data.network_mode },
    { label: "Финансовое исполнение", value: data.financial_execution },
    { label: "Mainnet broadcast", value: data.mainnet_broadcast },
    { label: "RPC connectivity", value: data.rpc_connectivity },
    { label: "Ожидающие транзакции", value: data.pending_transactions ?? 0 },
    { label: "Неудачные транзакции", value: data.failed_transactions ?? 0 },
    { label: "Адреса в backfill", value: data.backfill_addresses ?? 0 },
    { label: "TRON Shasta USDT", value: data.tron_shasta_usdt },
    { label: "Адаптер EVM", value: data.adapter_status?.evm },
    { label: "Адаптер Solana", value: data.adapter_status?.solana },
    { label: "Адаптер TRON Shasta", value: data.adapter_status?.tron_shasta },
    { label: "Адаптер TRON Mainnet", value: data.adapter_status?.tron_mainnet },
    { label: "Admin Telegram ID", value: data.admin_telegram_id },
  ]);
}

function paintAuditLogs(data) {
  if (
    !isRecord(data) ||
    !Array.isArray(data.events) ||
    !data.events.every((entry) =>
      isRecord(entry) &&
      typeof entry.action === "string" &&
      isNullableString(entry.created_at) &&
      (entry.user_id === null || Number.isInteger(entry.user_id)) &&
      isNullableString(entry.source) &&
      isNullableString(entry.details)
    )
  ) {
    throw new Error("Сервер вернул некорректный журнал аудита");
  }
  $("stats").classList.add("hidden");
  $("people").classList.add("hidden");

  const manager = document.createElement("section");
  manager.className = "fee-manager";
  const heading = document.createElement("h2");
  heading.textContent = "Журнал аудита";
  manager.append(heading);

  const events = data.events;
  const list = document.createElement("div");
  list.className = "fee-rule-list";
  for (const entry of events) {
    const event = document.createElement("article");
    event.className = "fee-audit-event";
    const summary = document.createElement("p");
    summary.textContent =
      `${when(entry.created_at)} · ${entry.action} · пользователь ${entry.user_id ?? "—"} · ${entry.source || "—"}`;
    event.append(summary);

    if (entry.details) {
      const details = document.createElement("details");
      const detailsSummary = document.createElement("summary");
      detailsSummary.textContent = "Показать детали";
      const content = document.createElement("pre");
      content.textContent = entry.details;
      details.append(detailsSummary, content);
      event.append(details);
    }
    list.append(event);
  }
  if (!events.length) {
    const empty = document.createElement("p");
    empty.textContent = "Записей аудита пока нет.";
    list.append(empty);
  }
  manager.append(list);
  $("list").replaceChildren(manager);
}

function validateTreasuryData(data) {
  const groups = [
    "accounts",
    "intents",
    "executions",
    "settlements",
    "clearings",
  ];
  if (!isRecord(data) || typeof data.available !== "boolean") {
    throw new Error("Сервер вернул некорректные данные Treasury");
  }
  for (const group of groups) {
    if (!Array.isArray(data[group]) || !data[group].every(isRecord)) {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  if (
    !isRecord(data.audit) ||
    !["intent_events", "payout_events", "clearing_events"].every(
      (key) => Array.isArray(data.audit[key]) && data.audit[key].every(isRecord),
    )
  ) {
    throw new Error("Сервер вернул некорректные данные Treasury");
  }
  for (const account of data.accounts) {
    if (
      !hasStringFields(account, ["network", "asset", "status", "reserved_amount"]) ||
      !isNullableString(account.address) ||
      !isNullableString(account.unavailable_reason) ||
      typeof account.requires_refresh !== "boolean" ||
      !isNullableString(account.verified_at) ||
      typeof account.reserved_amount !== "string" ||
      (account.verified_balance !== null &&
        typeof account.verified_balance !== "string") ||
      (account.available_amount !== null &&
        typeof account.available_amount !== "string")
    ) {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  for (const intent of data.intents) {
    if (
      !hasStringFields(intent, [
        "id",
        "network",
        "asset",
        "amount",
        "amount_base_units",
        "status",
      ]) ||
      !Array.isArray(intent.approvals) ||
      !intent.approvals.every((approval) =>
        isRecord(approval) &&
        hasStringFields(approval, ["actor", "status"]) &&
        isNullableString(approval.approved_at)
      ) ||
      (intent.estimated_network_fee !== null &&
        typeof intent.estimated_network_fee !== "string")
    ) {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  for (const execution of data.executions) {
    if (typeof execution.status !== "string") {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  for (const settlement of data.settlements) {
    if (
      !hasStringFields(settlement, [
        "id",
        "network",
        "asset",
        "expected_amount",
        "expected_usd_amount",
        "status",
      ]) ||
      !Array.isArray(settlement.items) ||
      !settlement.items.every((item) =>
        isRecord(item) &&
        typeof item.amount === "string" &&
        Number.isInteger(item.fee_assessment_id)
      ) ||
      (settlement.reconciled_amount !== null &&
        typeof settlement.reconciled_amount !== "string") ||
      (settlement.evidence_amount !== null &&
        typeof settlement.evidence_amount !== "string")
    ) {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  for (const clearing of data.clearings) {
    if (
      typeof clearing.status !== "string" ||
      typeof clearing.source_amount_base_units !== "string" ||
      typeof clearing.destination_amount_base_units !== "string"
    ) {
      throw new Error("Сервер вернул некорректные данные Treasury");
    }
  }
  return data;
}

function paintTreasury(data) {
  validateTreasuryData(data);
  $("stats").classList.add("hidden");
  $("people").classList.add("hidden");
  $("pager").classList.add("hidden");

  const manager = document.createElement("section");
  manager.className = "fee-manager";
  const heading = document.createElement("h2");
  heading.textContent = "Treasury operations";
  const note = document.createElement("p");
  note.textContent = `${
    data.balance_scope ||
    "Treasury balances and reconciliation evidence are read-only."
  } No approval, broadcast, or settlement actions are available from this view.`;
  manager.append(heading, note);

  const addRecords = (titleText, records, emptyText, toFields) => {
    const headingNode = document.createElement("h3");
    headingNode.textContent = titleText;
    manager.append(headingNode);
    const list = document.createElement("div");
    list.className = "fee-rule-list";
    for (const record of records) {
      const card = document.createElement("article");
      card.className = "fee-audit-event";
      const summary = document.createElement("p");
      summary.textContent = record.title || record.id || "Treasury record";
      card.append(summary);
      const details = document.createElement("div");
      for (const [label, value] of toFields(record)) {
        const row = document.createElement("p");
        row.textContent = `${label}: ${value ?? "—"}`;
        details.append(row);
      }
      card.append(details);
      list.append(card);
    }
    if (!records.length) {
      const empty = document.createElement("p");
      empty.textContent = emptyText;
      list.append(empty);
    }
    manager.append(list);
  };

  if (!data.available) {
    const unavailable = document.createElement("p");
    unavailable.textContent =
      data.unavailable_reason || "Treasury data is unavailable for this schema.";
    manager.append(unavailable);
  }

  addRecords(
    "Accounts and liquidity",
    data.accounts,
    "No Treasury accounts are configured.",
    (account) => [
      ["Network / asset", `${account.network} · ${account.asset}`],
      ["Account status", account.status],
      ["Address", account.address],
      [
        "Verified balance",
        account.verified_balance == null
          ? `Unavailable · ${account.unavailable_reason || "not verified"}`
          : account.verified_balance,
      ],
      ["Active reservations", account.reserved_amount],
      [
        "Available",
        account.available_amount == null
          ? `Unavailable · ${account.unavailable_reason || "not verified"}`
          : account.available_amount,
      ],
      ["Evidence requires refresh", account.requires_refresh],
      ["Observed block", account.observed_block_number],
      ["Evidence hash", account.evidence_hash],
      ["Verified at", account.verified_at],
    ],
  );
  addRecords(
    "Payout intents and approvals",
    data.intents,
    "No payout intents are recorded.",
    (intent) => [
      ["Intent", intent.id],
      ["Network / asset", `${intent.network} · ${intent.asset}`],
      [
        "Amount",
        `${intent.amount} ${intent.asset} (${intent.amount_base_units} base units)`,
      ],
      [
        "Estimated network fee",
        intent.estimated_network_fee == null
          ? `Unavailable · ${intent.estimated_network_fee_reason || "fee unit not recorded"}`
          : `${intent.estimated_network_fee} ${intent.estimated_network_fee_asset || ""}`,
      ],
      ["Destination", intent.destination_address],
      ["Intent state", intent.status],
      ["Expires", intent.expires_at],
      ["Created", intent.created_at],
      [
        "Approval records",
        intent.approvals
          .map((approval) =>
            `${approval.actor}: ${approval.status} · ${approval.approved_at || "—"}`,
          )
          .join("; ") || "None",
      ],
    ],
  );
  addRecords(
    "Payout execution",
    data.executions,
    "No payout executions are recorded.",
    (execution) => [
      ["Execution", execution.id],
      ["Intent", execution.intent_id],
      ["Execution state", execution.status],
      ["Broadcast state", execution.broadcast_status],
      ["Broadcast attempts", execution.broadcast_attempt_count],
      ["Transaction", execution.transaction_id],
      ["Chain confirmed", execution.chain_confirmed_at],
      ["Exchange state", execution.exchange_status_code],
      ["Exchange last checked", execution.exchange_last_checked_at],
      ["Updated", execution.updated_at],
    ],
  );
  addRecords(
    "Fee settlement and reconciliation",
    data.settlements,
    "No Treasury settlement records are recorded.",
    (settlement) => [
      ["Settlement", settlement.id],
      ["Treasury account", settlement.treasury_account_id],
      ["Network / asset", `${settlement.network} · ${settlement.asset}`],
      ["Expected amount", `${settlement.expected_amount} ${settlement.asset}`],
      ["Expected USD", settlement.expected_usd_amount],
      ["Settlement state", settlement.status],
      ["External transaction", settlement.external_tx_hash],
      [
        "Reconciled amount",
        settlement.reconciled_amount == null
          ? null
          : `${settlement.reconciled_amount} ${settlement.asset}`,
      ],
      ["Reconciled at", settlement.reconciled_at],
      ["Evidence network / asset IDs", `${settlement.evidence_network_id || "—"} / ${settlement.evidence_asset_token_id || "—"}`],
      [
        "Evidence amount",
        settlement.evidence_amount == null
          ? null
          : `${settlement.evidence_amount} ${settlement.asset}`,
      ],
      [
        "Settlement items",
        settlement.items
          .map(
            (item) =>
              `${item.amount} ${settlement.asset} · fee assessment ${item.fee_assessment_id}`,
          )
          .join("; ") || "None",
      ],
      ["Created", settlement.created_at],
    ],
  );
  addRecords(
    "Clearing and reconciliation",
    data.clearings,
    "No clearing records are recorded.",
    (clearing) => [
      ["Clearing", clearing.id],
      ["Reconciliation state", clearing.status],
      [
        "Source amount",
        clearing.source_amount_base_units == null
          ? "—"
          : `${clearing.source_amount_base_units} base units`,
      ],
      ["Source network / asset IDs", `${clearing.source_network_id} / ${clearing.source_asset_token_id}`],
      [
        "Destination amount",
        clearing.destination_amount_base_units == null
          ? "—"
          : `${clearing.destination_amount_base_units} base units`,
      ],
      ["Destination network / asset IDs", `${clearing.destination_network_id} / ${clearing.destination_asset_token_id}`],
      ["Payout / intent / execution", `${clearing.destination_payout_id || "—"} / ${clearing.destination_intent_id || "—"} / ${clearing.destination_execution_id || "—"}`],
      ["Retries", clearing.retry_count],
      ["Last error code", clearing.last_error_code],
      ["Evidence hash", clearing.evidence_hash],
      ["Reconciled", clearing.reconciled_at],
      ["Updated", clearing.updated_at],
    ],
  );

  const audit = data.audit;
  const auditRecords = [
    ...(audit.intent_events || []).map((event) => ({
      title: `Intent ${event.event_type}`,
      reference: event.intent_id,
      state: "—",
      actor: event.actor,
      evidence_hash: "—",
      created_at: event.created_at,
    })),
    ...(audit.payout_events || []).map((event) => ({
      title: `Payout ${event.event_type}`,
      reference: event.execution_id,
      state: `${event.from_state || "—"} → ${event.to_state || "—"}`,
      actor: event.actor,
      evidence_hash: event.evidence_hash,
      created_at: event.created_at,
    })),
    ...(audit.clearing_events || []).map((event) => ({
      title: `Clearing ${event.event_type}`,
      reference: event.clearing_id,
      state: `${event.from_status || "—"} → ${event.to_status || "—"}`,
      actor: event.actor,
      evidence_hash: event.evidence_hash,
      created_at: event.created_at,
    })),
  ];
  addRecords(
    "Treasury audit history",
    auditRecords,
    "No Treasury audit events are recorded.",
    (event) => [
      ["Record", event.reference],
      ["State transition", event.state],
      ["Actor", event.actor],
      ["Evidence hash", event.evidence_hash],
      ["Created", event.created_at],
    ],
  );
  $("list").replaceChildren(manager);
}

function paintPager(pagination, rowCount) {
  const pager = $("pager");
  pager.replaceChildren();
  const { offset, limit } = pagination;
  const hasMore = pagination.has_more && offset < MAX_FEED_OFFSET;
  if (offset === 0 && !hasMore) {
    pager.classList.add("hidden");
    return;
  }

  if (offset > 0) {
    const previous = document.createElement("button");
    previous.type = "button";
    previous.className = "ghost";
    previous.textContent = "Назад";
    previous.onclick = () => {
      feedOffset = Math.max(0, offset - limit);
      load();
    };
    pager.append(previous);
  }

  const range = document.createElement("span");
  range.textContent = rowCount
    ? `Записи ${offset + 1}–${offset + rowCount}`
    : "Записей нет";
  pager.append(range);

  if (hasMore) {
    const next = document.createElement("button");
    next.type = "button";
    next.className = "ghost";
    next.textContent = "Дальше";
    next.onclick = () => {
      feedOffset = Math.min(offset + limit, MAX_FEED_OFFSET);
      load();
    };
    pager.append(next);
  }
  pager.classList.remove("hidden");
}

function paint(data) {
  if (
    !isRecord(data) ||
    !Array.isArray(data.items) ||
    !data.items.every(isRecord) ||
    !Array.isArray(data.people) ||
    !data.people.every(isRecord) ||
    !Array.isArray(data.customer_balances) ||
    !data.customer_balances.every((balance) =>
      isRecord(balance) && hasStringFields(balance, ["network", "symbol", "amount"])
    ) ||
    !isRecord(data.stats) ||
    ![
      "shown",
      "people",
      "onchain",
      "ledger",
      "checks",
      "invoices",
      "alerts",
    ].every((field) => Number.isInteger(data.stats[field]) && data.stats[field] >= 0) ||
    !isRecord(data.pagination) ||
    !isRecord(data.people_pagination) ||
    !data.items.every((item) =>
      isRecord(item) &&
      hasStringFields(item, ["uid", "kind", "title", "subtitle", "amount", "symbol", "status"]) &&
      isNullableString(item.when) &&
      Array.isArray(item.fields) &&
      item.fields.every((field) =>
        isRecord(field) && hasStringFields(field, ["k", "v"])
      )
    ) ||
    !data.people.every((person) =>
      isRecord(person) &&
      Number.isInteger(person.telegram_id) &&
      hasStringFields(person, ["status", "access_status", "label"]) &&
      isNullableString(person.username) &&
      isNullableString(person.last_activity) &&
      Array.isArray(person.wallets) &&
      person.wallets.every((wallet) =>
        isRecord(wallet) &&
        Number.isInteger(wallet.id) &&
        hasStringFields(wallet, ["name", "status", "wallet_type"]) &&
        typeof wallet.selected === "boolean" &&
        Array.isArray(wallet.balances) &&
        wallet.balances.every((balance) =>
          isRecord(balance) && hasStringFields(balance, ["network", "symbol", "amount"])
        ) &&
        Array.isArray(wallet.addresses) &&
        wallet.addresses.every((address) =>
          isRecord(address) && hasStringFields(address, ["network", "address"])
        )
      )
    )
  ) {
    throw new Error("Сервер вернул некорректные данные панели");
  }
  $("stats").classList.remove("hidden");
  $("people").classList.remove("hidden");
  items = data.items;
  const peopleMode =
    activeView === "users" || activeView === "wallets" || kind === "people";
  const page = peopleMode
    ? data.people_pagination
    : data.pagination;
  const pageCount = peopleMode ? data.people.length : items.length;
  if (
    !Number.isInteger(page.offset) ||
    page.offset < 0 ||
    page.offset > MAX_FEED_OFFSET ||
    !Number.isInteger(page.limit) ||
    page.limit < 1 ||
    page.limit > 200 ||
    typeof page.has_more !== "boolean"
  ) {
    throw new Error("Сервер вернул некорректные данные пагинации");
  }
  paintPager(page, pageCount);
  const s = data.stats;
  const stats = [
    ["Операции", s.shown],
    ["On-chain", s.onchain],
    ["В боте", s.ledger],
    ["Чеки", s.checks],
    ["Ошибки", s.alerts],
  ];
  for (const balance of data.customer_balances) {
    stats.push([
      `Доступно клиентам · ${balance.network} ${balance.symbol} (ledger)`,
      balance.amount,
    ]);
  }
  $("stats").replaceChildren();
  for (const [label, n] of stats) {
    const stat = document.createElement("div");
    stat.className = "stat";
    const labelNode = document.createElement("span");
    labelNode.textContent = label;
    const valueNode = document.createElement("b");
    valueNode.textContent = n;
    stat.append(labelNode, valueNode);
    $("stats").append(stat);
  }

  const people = data.people;
  $("people").classList.toggle("hidden", !people.length);
  $("people").replaceChildren();
  for (const person of people) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "person";
    const name = document.createElement("b");
    name.textContent = person.username ? "@" + person.username : "id " + person.telegram_id;
    const status = document.createElement("small");
    status.textContent = person.status + " · " + person.telegram_id;
    button.append(name, status);
    button.onclick = () => openPerson(person);
    $("people").append(button);
  }

  if (!items.length) {
    if (peopleMode && people.length) {
      $("list").replaceChildren();
      return;
    }
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "Ничего не нашли. Попробуй @username, id, код чека или адрес.";
    $("list").replaceChildren(empty);
    return;
  }
  $("list").replaceChildren();
  for (const row of items) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "row";
    button.dataset.uid = row.uid;
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = KIND[row.kind] || row.kind;
    const description = document.createElement("span");
    const title = document.createElement("h3");
    title.textContent = row.title;
    const subtitle = document.createElement("p");
    subtitle.textContent = row.subtitle;
    description.append(title, subtitle);
    const amount = document.createElement("span");
    amount.className = "amt";
    const amountValue = document.createElement("b");
    amountValue.textContent = row.amount + " " + row.symbol;
    const status = document.createElement("span");
    status.textContent = row.status + " · " + when(row.when);
    amount.append(amountValue, status);
    button.append(badge, description, amount);
    button.onclick = () => openItem(button.dataset.uid);
    $("list").append(button);
  }
}

async function load() {
  const sequence = ++loadSequence;
  activeLoadController?.abort();
  activeLoadController = new AbortController();
  const signal = activeLoadController.signal;

  try {
  paintNotice("Загрузка", "Получаем актуальные данные…");
  $("filters").classList.toggle(
    "hidden",
    activeView === "fees" ||
      activeView === "status" ||
      activeView === "audit" ||
      activeView === "treasury",
  );
  $("q").disabled = ["fees", "status", "audit", "treasury"].includes(
    activeView,
  );
  if (activeView === "fees") {
    const data = await api("/panel/api/fees", { signal });
    if (sequence !== loadSequence) return;
    paintFees(data);
    return;
  }
  if (activeView === "status") {
    const data = await api("/panel/api/status", { signal });
    if (sequence !== loadSequence) return;
    paintStatus(data);
    return;
  }
  if (activeView === "treasury") {
    const data = await api("/panel/api/treasury", { signal });
    if (sequence !== loadSequence) return;
    paintTreasury(data);
    return;
  }
  if (activeView === "audit") {
    const data = await api("/panel/api/audit-logs", { signal });
    if (sequence !== loadSequence) return;
    paintAuditLogs(data);
    return;
  }
  const viewKind = activeView === "search"
    ? "all"
    : ({
    users: "people",
    wallets: "people",
    transactions: "tx",
    deposits: "deposit",
    withdrawals: "withdrawal",
    }[activeView] || kind);
  const q = $("q").value.trim();
  const data = await api(
    `/panel/api/feed?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(viewKind)}&limit=${FEED_LIMIT}&offset=${feedOffset}`,
    { signal },
  );
  if (sequence !== loadSequence) return;
  paint(data);
  } catch (err) {
    if (sequence !== loadSequence || err.name === "AbortError") return;
    if (err.status === 401) {
      ++loadSequence;
      activeLoadController?.abort();
      activeLoadController = null;
      feedOffset = 0;
      clearPanelContent();
      showApp(false);
      $("gateErr").textContent = "Сессия истекла. Войдите снова.";
      return;
    }
    const title = activeView === "search"
      ? "Ошибка поиска"
      : "Не удалось загрузить раздел";
    paintNotice(
      title,
      err.message,
      [],
      err.status === 403 ? null : () => load(),
    );
  }
}

$("loginForm").onsubmit = async (e) => {
  e.preventDefault();
  $("gateErr").textContent = "";
  try {
    const token = $("token").value;
    const loginPath = isLoopbackHost
      ? "/panel/api/login-local"
      : "/panel/api/login";
    await api(loginPath, { method: "POST", body: JSON.stringify({ token }) });
    $("token").value = "";
    $("gateErr").textContent = "";
    feedOffset = 0;
    showApp(true);
    load().catch((err) => paintNotice("Ошибка загрузки панели", err.message));
  } catch (err) {
    $("token").value = "";
    $("gateErr").textContent = err.message;
  }
};

$("logout").onclick = async () => {
  let logoutError = null;
  try {
    await api("/panel/api/logout", { method: "POST", body: "{}" });
  } catch (err) {
    logoutError = err;
  } finally {
    ++loadSequence;
    activeLoadController?.abort();
    activeLoadController = null;
    feedOffset = 0;
    clearPanelContent();
    showApp(false);
  }
  $("token").value = "";
  $("gateErr").textContent = logoutError ? logoutError.message : "";
};

$("q").oninput = () => {
  clearTimeout(timer);
  feedOffset = 0;
  timer = setTimeout(
    () => load().catch((err) => paintNotice("Ошибка поиска", err.message)),
    220,
  );
};

$("filters").onclick = (e) => {
  const btn = e.target.closest("[data-kind]");
  if (!btn) return;
  kind = btn.dataset.kind;
  activeView = "dashboard";
  feedOffset = 0;
  document.querySelectorAll(".section").forEach((el) => {
    el.classList.toggle("on", el.dataset.view === activeView);
  });
  document.querySelectorAll(".chip").forEach((el) => el.classList.toggle("on", el === btn));
  load().catch((err) => paintNotice("Ошибка загрузки", err.message));
};

$("sections").onclick = (e) => {
  const btn = e.target.closest("[data-view]");
  if (!btn) return;
  activeView = btn.dataset.view;
  feedOffset = 0;
  document.querySelectorAll(".section").forEach((el) => {
    el.classList.toggle("on", el === btn);
  });
  if (activeView === "search") $("q").focus();
  load().catch((err) => {
    paintNotice("Не удалось загрузить раздел", err.message);
  });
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
  .catch((err) => {
    clearPanelContent();
    showApp(false);
    if (err.status !== 401) {
      $("gateErr").textContent = err.message || "Не удалось проверить сессию";
    }
  });
