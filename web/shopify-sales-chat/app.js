const messagesEl = document.getElementById("messages");
const formEl = document.getElementById("chat-form");
const inputEl = document.getElementById("message-input");
const quickButtons = document.querySelectorAll("[data-message]");
const traceRouteEl = document.getElementById("trace-route");
const traceEmptyEl = document.getElementById("trace-empty");
const traceStepsEl = document.getElementById("trace-steps");

let sessionId = localStorage.getItem("shopify-sales-chat-session") || "";

function addMessage(role, text) {
  const item = document.createElement("div");
  item.className = `message ${role}`;
  item.textContent = text;
  messagesEl.appendChild(item);
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function updateTrace(trace = []) {
  traceStepsEl.innerHTML = "";

  if (!Array.isArray(trace) || trace.length === 0) {
    traceRouteEl.textContent = "Idle";
    traceEmptyEl.hidden = false;
    traceStepsEl.hidden = true;
    return;
  }

  const routeStep = trace.find((item) => item.type === "Route");
  traceRouteEl.textContent = routeStep?.content || "Active";
  traceEmptyEl.hidden = true;
  traceStepsEl.hidden = false;

  trace.forEach((item) => {
    const card = document.createElement("section");
    card.className = "trace-step";

    const label = document.createElement("p");
    label.className = "trace-step-label";
    label.textContent = item.type;

    const body = document.createElement("pre");
    body.textContent = item.content;

    card.appendChild(label);
    card.appendChild(body);
    traceStepsEl.appendChild(card);
  });
}

function getDisplayReply(reply) {
  if (!reply) return "No response was returned.";
  const traceIndex = reply.indexOf("\n[TRACE]");
  if (traceIndex >= 0) {
    return reply.slice(0, traceIndex);
  }
  return reply;
}

async function sendMessage(text) {
  const trimmed = text.trim();
  if (!trimmed) return;

  addMessage("user", trimmed);
  inputEl.value = "";
  setBusy(true);

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sessionId, message: trimmed })
    });
    const data = await response.json();
    sessionId = data.sessionId || sessionId;
    localStorage.setItem("shopify-sales-chat-session", sessionId);
    addMessage("assistant", getDisplayReply(data.reply));
    updateTrace(data.trace || []);
  } catch (error) {
    addMessage("assistant", `Request failed: ${error.message}`);
    updateTrace([
      { type: "Route", content: "ERROR" },
      { type: "Observation", content: error.message }
    ]);
  } finally {
    setBusy(false);
    inputEl.focus();
  }
}

function setBusy(busy) {
  formEl.querySelector("button").disabled = busy;
}

formEl.addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(inputEl.value);
});

quickButtons.forEach((button) => {
  button.addEventListener("click", () => sendMessage(button.dataset.message || ""));
});

addMessage(
  "assistant",
  "The Shopify sales assistant is ready. Ask a sales question to inspect the agent trace on the right."
);
