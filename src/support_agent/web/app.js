"use strict";

const byId = (id) => document.getElementById(id);
const customerPanel = byId("customer-panel");
const staffPanel = byId("staff-panel");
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

function chooseTab(tab) {
  for (const item of tabs) {
    const active = item === tab;
    item.setAttribute("aria-selected", String(active));
    item.tabIndex = active ? 0 : -1;
  }
  customerPanel.hidden = tab.id !== "customer-tab";
  staffPanel.hidden = tab.id !== "staff-tab";
  if (!customerPanel.hidden) void refreshConversation();
}

for (const tab of tabs) {
  tab.addEventListener("click", () => chooseTab(tab));
  tab.addEventListener("keydown", (event) => {
    if (!["Home", "End", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const index = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : 1 - tabs.indexOf(tab);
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
      item.append(element("span", isCustomer ? "客户" : "售后助手"), element("p", text));
      return item;
    }));
    messageList.hidden = !messages.length;
    byId("empty-chat").hidden = Boolean(messages.length);
    const chatBody = byId("chat-body");
    chatBody.scrollTop = chatBody.scrollHeight;
  }

  const approval = next?.approval;
  const waiting = approval
    ? "订单 #" + approval.order_id + " 的 " + approval.amount + " " + approval.currency + " 退款正在等待审批，结果会自动更新。"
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

byId("refund-example").addEventListener("click", () => {
  useExample("Refund order " + demoOrder("refund") + ", it arrived broken.");
});
byId("order-example").addEventListener("click", () => {
  useExample("Where is order " + demoOrder("track") + "?");
});
byId("policy-example").addEventListener("click", () => useExample("How long is the warranty on e-bikes?"));

byId("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = messageInput.value.trim();
  if (customerBusy || !message || conversation?.status === "awaiting_approval") return;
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
  if (!count) emptyMessage = queueLoaded ? "目前没有待审批申请。" : "填写审核员信息后加载待审批申请。";
  notice("queue-empty", emptyMessage);
}

function approvalCard(request) {
  const card = element("article", "", "card request");
  const header = element("header", "", "request-header");
  const title = element("div", "");
  title.append(
    element("h3", "订单 #" + request.order_id),
    element("p", request.item + " · 客户 " + request.customer_id),
  );
  header.append(title, element("span", request.amount + " " + request.currency, "amount"));

  const form = element("form", "", "decision");
  const label = element("label", "审批备注（选填）");
  const note = document.createElement("textarea");
  note.rows = 2;
  note.maxLength = 500;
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

  card.append(header, element("p", "申请原因：" + request.reason, "reason"), form);
  return card;
}

async function resolveApproval(request, approved, note, card) {
  const reviewer = reviewerInput.value.trim();
  if (staffBusy || !byId("staff-form").reportValidity()) return;
  if (!reviewer) {
    notice("staff-error", "请输入审核员姓名。");
    return;
  }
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
    const reply = result.reply ? "\n" + result.reply : "";
    notice("staff-result", "订单 #" + request.order_id + " 已提交审批决定。" + reply);
  } catch (error) {
    notice("staff-error", error.status === 404 ? "这条申请已不在队列中，请重新加载待审批。" : error.message);
  } finally {
    setStaffBusy(false);
  }
}

byId("staff-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (staffBusy) return;
  setStaffBusy(true);
  notice("staff-error");
  try {
    const items = await api("/approvals", staffHeaders());
    queueList.replaceChildren(...items.map(approvalCard));
    queueLoaded = true;
    updateQueueSummary();
  } catch (error) {
    notice("staff-error", error.status === 401 ? "审核员密钥无效。" : error.message);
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

loadCustomer();
