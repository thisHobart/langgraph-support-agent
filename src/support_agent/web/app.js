"use strict";

const byId = (id) => document.getElementById(id);
const customerPanel = byId("customer-panel");
const customerSelect = byId("customer");
const messageInput = byId("message");
const messageList = byId("messages");
const approvalBanner = byId("approval-banner");
const tabs = [...document.querySelectorAll('[role="tab"]')];
const samples = [...document.querySelectorAll(".sample")];
const queueList = byId("queue-list");
const staffKey = byId("staff-key");
const reviewerInput = byId("reviewer");
const statusLabels = { idle: "新会话", answered: "已有回复", awaiting_approval: "待人工审批" };
const demoProductNames = Object.entries({
  "Aero commuter helmet": "通勤骑行头盔",
  "Nordwind City e-bike": "城市通勤电动自行车",
  "Folding bike lock": "折叠自行车锁",
  "Rain cover": "防雨罩",
  "Bottle cage": "自行车水壶架",
  "Pannier bags": "自行车驮包",
});

let customerId = customerSelect.value;
let threadId = null;
let conversation = null;
let customerBusy = false;
let staffBusy = false;
let queueLoaded = false;

async function api(path, headers, body) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: body === undefined ? headers : { ...headers, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = new Error(typeof payload?.detail === "string" ? payload.detail : "请求失败，请稍后重试。");
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function notice(id, message = "") {
  const node = byId(id);
  node.textContent = message;
  node.hidden = !message;
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function formatAmount(amount, currency) {
  return amount + (currency === "EUR" ? " 欧元" : " " + currency);
}

function localizeProductNames(text) {
  return demoProductNames.reduce((display, [name, localized]) => display.replaceAll(name, localized), text);
}

function chooseTab(tab) {
  for (const item of tabs) {
    const active = item === tab;
    item.setAttribute("aria-selected", String(active));
    item.tabIndex = active ? 0 : -1;
    byId(item.getAttribute("aria-controls")).hidden = !active;
  }
  if (!customerPanel.hidden) void refreshConversation();
  if (tab.id === "model-tab" && !currentModelSettings) void manageModelSettings("load");
}

for (const tab of tabs) {
  tab.addEventListener("click", () => chooseTab(tab));
  tab.addEventListener("keydown", (event) => {
    if (!["Home", "End", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const direction = ["ArrowDown", "ArrowRight"].includes(event.key) ? 1 : -1;
    let index = (tabs.indexOf(tab) + direction + tabs.length) % tabs.length;
    if (event.key === "Home") index = 0;
    if (event.key === "End") index = tabs.length - 1;
    chooseTab(tabs[index]);
    tabs[index].focus();
  });
}

function customerHeaders() {
  return { "X-Customer-Id": customerId };
}

function rememberThread(id) {
  threadId = id;
  const key = "support-thread:" + customerId;
  if (id) sessionStorage.setItem(key, id);
  else sessionStorage.removeItem(key);
}

function setCustomerBusy(busy) {
  customerBusy = busy;
  customerSelect.disabled = busy;
  byId("refresh-chat").disabled = busy || !threadId;
  byId("new-chat").disabled = busy || !threadId;
  const locked = busy || conversation?.status === "awaiting_approval";
  byId("send").disabled = locked;
  messageInput.disabled = locked;
  samples.forEach((button) => { button.disabled = locked; });
}

function renderConversation(next) {
  const previousMessages = conversation?.messages;
  conversation = next;
  const status = next?.status ?? "idle";
  const badge = byId("conversation-status");
  if (badge.dataset.state !== status) {
    badge.dataset.state = status;
    badge.textContent = statusLabels[status];
  }
  const messages = next?.messages ?? [];
  if (JSON.stringify(previousMessages) !== JSON.stringify(messages)) {
    messageList.replaceChildren(...messages.map(({ role, text }) => {
      const isCustomer = role === "customer";
      const item = element("li", "", isCustomer ? "message customer" : "message");
      const displayed = isCustomer ? text : localizeProductNames(text);
      item.append(element("span", isCustomer ? "客户" : "售后助手"), element("p", displayed));
      return item;
    }));
    messageList.hidden = !messages.length;
    byId("empty-chat").hidden = Boolean(messages.length);
    const chatBody = byId("chat-body");
    chatBody.scrollTop = chatBody.scrollHeight;
  }

  const approval = next?.approval;
  const waiting = approval
    ? "订单 #" + approval.order_id + " 的 " + formatAmount(approval.amount, approval.currency) + " 退款正在等待审批，结果会自动更新。"
    : "";
  if (approvalBanner.textContent !== waiting) notice("approval-banner", waiting);
  setCustomerBusy(customerBusy);
}

async function refreshConversation() {
  if (!threadId || customerBusy) return;
  setCustomerBusy(true);
  try {
    const current = await api("/chat/" + encodeURIComponent(threadId) + "/state", customerHeaders());
    renderConversation(current);
    notice("chat-error");
  } catch (error) {
    if (error.status === 404) {
      rememberThread(null);
      renderConversation(null);
      notice("chat-error", "会话已找不到，请重新发起会话。");
    } else {
      notice("chat-error", "读取会话结果失败，请刷新重试。");
    }
  } finally {
    setCustomerBusy(false);
  }
}

function loadCustomer() {
  customerId = customerSelect.value;
  threadId = sessionStorage.getItem("support-thread:" + customerId);
  messageInput.value = "";
  notice("chat-error");
  renderConversation(null);
  byId("refund-example-detail").textContent = "订单 #" + demoOrder("refund") + " · 需人工审批";
  byId("order-example-detail").textContent = "订单 #" + demoOrder("track");
  void refreshConversation();
}

function demoOrder(action) {
  if (customerId === "C200") return "2001";
  return action === "refund" ? "1001" : "1002";
}

customerSelect.addEventListener("change", loadCustomer);
byId("refresh-chat").addEventListener("click", refreshConversation);
byId("new-chat").addEventListener("click", () => {
  rememberThread(null);
  messageInput.value = "";
  notice("chat-error");
  renderConversation(null);
  messageInput.focus();
});

function useExample(text) {
  messageInput.value = text;
  messageInput.focus();
}

function damagedRefundMessage(orderId) {
  return "订单 " + orderId + " 收到时商品已损坏，请帮我申请退款。";
}

byId("refund-example").addEventListener("click", () => {
  useExample(damagedRefundMessage(demoOrder("refund")));
});
byId("order-example").addEventListener("click", () => {
  useExample("请问订单 " + demoOrder("track") + " 的物流进度怎么样了？");
});
byId("policy-example").addEventListener("click", () => useExample("请问电动自行车的保修期有多长？"));

byId("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = messageInput.value.trim();
  if (customerBusy || conversation?.status === "awaiting_approval") return;
  if (!message) {
    notice("chat-error", "请输入消息后再发送。");
    messageInput.focus();
    return;
  }
  setCustomerBusy(true);
  notice("chat-error");
  try {
    const result = await api("/chat", customerHeaders(), { message, thread_id: threadId });
    rememberThread(result.thread_id);
    const messages = [...(conversation?.messages ?? []), { role: "customer", text: message }];
    if (!result.approval && result.reply) messages.push({ role: "assistant", text: result.reply });
    renderConversation({ messages, status: result.status, approval: result.approval });
    messageInput.value = "";
  } catch (error) {
    notice("chat-error", error.status === 409 ? "退款仍在审批中，请刷新结果。" : error.message);
  } finally {
    setCustomerBusy(false);
  }
});

window.setInterval(() => {
  if (!document.hidden && !customerPanel.hidden && conversation?.status === "awaiting_approval") {
    void refreshConversation();
  }
}, 3000);

function staffHeaders() {
  return { "X-Staff-Key": staffKey.value };
}

function staffReviewer() {
  if (!staffKey.value.trim()) {
    notice("staff-error", "请输入审核员密钥。");
    staffKey.focus();
    return null;
  }
  const reviewer = reviewerInput.value.trim();
  if (!reviewer) {
    notice("staff-error", "请输入审核员姓名。");
    reviewerInput.focus();
    return null;
  }
  return reviewer;
}

function showStaffError(error, fallback) {
  const messages = {
    401: "审核员密钥不正确，请核对后重试。",
    404: "这条申请已不在队列中，请重新查看待审批申请。",
    422: "提交的信息格式有误，请检查审核员姓名和审批备注。",
  };
  notice("staff-error", messages[error.status] ?? fallback);
}

function setStaffBusy(busy) {
  staffBusy = busy;
  byId("load-queue").disabled = busy;
  staffKey.disabled = busy;
  reviewerInput.disabled = busy;
  queueList.querySelectorAll("button, textarea").forEach((control) => { control.disabled = busy; });
}

function updateQueueSummary() {
  const count = queueList.childElementCount;
  notice("queue-count", queueLoaded ? String(count) : "");
  let emptyMessage = "";
  if (!count) emptyMessage = queueLoaded ? "目前没有待审批申请。" : "填写审核员密钥和姓名后，即可查看待审批申请。";
  notice("queue-empty", emptyMessage);
}

function approvalCard(request) {
  const card = element("article", "", "card request");
  const header = element("header", "", "request-header");
  const title = element("div", "");
  title.append(
    element("h3", "订单 #" + request.order_id),
    element("p", "商品：" + (request.item_zh ?? request.item) + " · 客户编号：" + request.customer_id),
  );
  header.append(title, element("span", formatAmount(request.amount, request.currency), "amount"));

  const form = element("form", "", "decision");
  const label = element("label", "审批备注（选填）");
  const note = document.createElement("textarea");
  note.rows = 2;
  note.maxLength = 500;
  note.placeholder = "可填写批准或拒绝的原因";
  label.append(note);

  const actions = element("div", "", "actions");
  const reject = element("button", "拒绝退款", "button decline");
  const approve = element("button", "批准退款", "button primary");
  reject.type = approve.type = "submit";
  actions.append(reject, approve);
  form.append(label, actions);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (event.submitter === approve || event.submitter === reject) {
      void resolveApproval(request, event.submitter === approve, note.value, card);
    }
  });

  const oldExample = "Refund order " + request.order_id + ", it arrived broken.";
  const reason = request.reason === oldExample ? damagedRefundMessage(request.order_id) : request.reason;
  card.append(header, element("p", "申请原因：" + reason, "reason"), form);
  return card;
}

async function resolveApproval(request, approved, note, card) {
  if (staffBusy) return;
  const reviewer = staffReviewer();
  if (!reviewer) return;
  setStaffBusy(true);
  notice("staff-error");
  notice("staff-result");
  try {
    const result = await api("/approvals/" + encodeURIComponent(request.thread_id), staffHeaders(), {
      approved, reviewer, note: note.trim() || null,
    });
    if (result.status === "awaiting_approval") {
      const updated = await api("/approvals", staffHeaders());
      queueList.replaceChildren(...updated.map(approvalCard));
    } else {
      card.remove();
    }
    updateQueueSummary();
    const amount = formatAmount(request.amount, request.currency);
    const outcomes = {
      refunded: "已批准退款，退款金额为 " + amount + "。",
      denied: "退款申请已拒绝。",
      rejected: "退款未执行。请核对订单状态。",
    };
    notice("staff-result", "订单 #" + request.order_id + "：" + (outcomes[result.review_outcome] ?? "审批决定已提交。"));
  } catch (error) {
    showStaffError(error, "暂时无法确认审批结果。请重新查看待审批申请，再核对客户会话。");
  } finally {
    setStaffBusy(false);
  }
}

byId("staff-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (staffBusy || !staffReviewer()) return;
  setStaffBusy(true);
  notice("staff-error");
  try {
    const items = await api("/approvals", staffHeaders());
    queueList.replaceChildren(...items.map(approvalCard));
    queueLoaded = true;
    updateQueueSummary();
  } catch (error) {
    showStaffError(error, "无法读取待审批申请，请稍后重试。");
  } finally {
    setStaffBusy(false);
  }
});

staffKey.addEventListener("input", () => {
  queueLoaded = false;
  queueList.replaceChildren();
  notice("staff-result");
  notice("staff-error");
  updateQueueSummary();
});

const modelForm = byId("model-form");
const modelProvider = byId("model-provider");
const modelBaseUrl = byId("model-base-url");
const modelApiKey = byId("model-api-key");
const modelId = byId("model-id");
const modelKeyVisibility = byId("show-model-key");
const fetchModelsButton = byId("fetch-models");
const availableModels = byId("available-models");
const testModelButton = byId("test-model-settings");
const saveModelButton = byId("save-model-settings");
let currentModelSettings = null;

function showProviderFields() {
  const option = modelProvider.selectedOptions[0];
  const saved = currentModelSettings?.provider === option.value ? currentModelSettings : null;
  modelBaseUrl.value = option.dataset.baseUrl ?? saved?.base_url ?? "";
  modelBaseUrl.readOnly = Boolean(option.dataset.baseUrl);
  modelId.value = saved?.model || option.dataset.model || "";
  modelApiKey.value = "";
  modelApiKey.type = "password";
  modelKeyVisibility.checked = false;
  modelApiKey.placeholder = saved?.has_api_key ? "同一接口地址可留空，继续使用已配置的密钥" : "输入模型服务的 API 密钥";
}

function renderModelSettings(settings) {
  currentModelSettings = settings;
  const option = Array.from(modelProvider.options).find((item) => item.value === settings.provider);
  if (option) modelProvider.value = option.value;
  showProviderFields();
  const active = option?.text ?? (settings.provider === "offline" ? "本地离线" : "Azure OpenAI");
  notice("active-model-settings", "当前使用：" + active + (settings.model ? " · " + settings.model : ""));
}

function showModelOptions(models) {
  const placeholder = element("option", "从列表选择模型");
  placeholder.value = "";
  const options = models.map((id) => {
    const option = element("option", id);
    option.value = id;
    return option;
  });
  availableModels.replaceChildren(placeholder, ...options);
  availableModels.hidden = !models.length;
}

async function manageModelSettings(action) {
  if (modelForm.getAttribute("aria-busy") === "true") return;
  notice("model-error");
  notice("model-result");
  if (action !== "load" && modelProvider.value === "openai" && !modelBaseUrl.value.trim()) {
    notice("model-error", "请输入第三方接口地址。");
    modelBaseUrl.focus();
    return;
  }
  const body = action === "load" ? undefined : {
    provider: modelProvider.value,
    base_url: modelBaseUrl.value,
    api_key: modelApiKey.value,
    model: modelId.value,
  };
  const controls = [
    modelProvider, modelBaseUrl, modelApiKey, modelId, modelKeyVisibility,
    fetchModelsButton, availableModels, testModelButton, saveModelButton,
  ];
  controls.forEach((control) => { control.disabled = true; });
  modelForm.setAttribute("aria-busy", "true");
  if (action === "load") notice("active-model-settings", "正在加载配置…");
  if (action === "test") notice("model-result", "正在测试连接…");
  if (action === "models") {
    showModelOptions([]);
    notice("model-result", "正在获取模型列表…");
  }
  try {
    const path = action === "test" || action === "models" ? `/model-settings/${action}` : "/model-settings";
    const result = await api(path, {}, body);
    if (action === "test") {
      notice("model-result", result.message);
    } else if (action === "models") {
      showModelOptions(result.models);
      const message = result.models.length ? `已获取 ${result.models.length} 个模型，可从列表选择或手动输入。` :
        "接口未返回模型，可以手动输入模型 ID。";
      notice("model-result", message);
    } else {
      renderModelSettings(result);
      if (action === "save") notice("model-result", "已保存。下一条消息会使用这个配置。");
    }
  } catch (error) {
    notice("model-result");
    if (action === "load") notice("active-model-settings");
    const message = error.status === 404 ? "本地后端缺少模型配置接口，请重启工作台服务后刷新页面。" : error.message;
    notice("model-error", message);
  } finally {
    modelForm.setAttribute("aria-busy", "false");
    controls.forEach((control) => { control.disabled = false; });
  }
}

for (const field of [modelProvider, modelBaseUrl, modelApiKey, modelId]) {
  field.addEventListener("input", () => {
    notice("model-error");
    notice("model-result");
  });
}
modelProvider.addEventListener("change", () => {
  showProviderFields();
  showModelOptions([]);
});
for (const field of [modelBaseUrl, modelApiKey]) {
  field.addEventListener("input", () => showModelOptions([]));
}
availableModels.addEventListener("change", () => {
  if (!availableModels.value) return;
  modelId.value = availableModels.value;
  availableModels.value = "";
});
modelKeyVisibility.addEventListener("change", () => { modelApiKey.type = modelKeyVisibility.checked ? "text" : "password"; });
fetchModelsButton.addEventListener("click", () => void manageModelSettings("models"));
testModelButton.addEventListener("click", () => void manageModelSettings("test"));
modelForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!saveModelButton.disabled) void manageModelSettings("save");
});

loadCustomer();
