/* Twiggy Genie Frontend — Streaming SSE Chat, 1-Click Confirmations, Visual Restaurant Explorer, Live Cart, SSE Orders, Voice & Group Orders */

let authToken = localStorage.getItem("twiggy_token") || "";
let currentUser = null;
let orderStream = null;
let ttsEnabled = false;
let recognition = null;
let isListening = false;
let exploreTimer = null;

const ORDER_STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

function showToast(msg, type = "info") {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = `toast ${type}`;
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.add("hidden"), 3400);
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = typeof data.detail === "string"
      ? data.detail
      : data.detail?.message || JSON.stringify(data.detail || "Request failed");
    throw new Error(msg);
  }
  return data;
}

function showAuthError(msg) {
  const el = document.getElementById("auth-error");
  el.textContent = msg;
  el.classList.remove("hidden");
}

function switchAuthTab(tab) {
  document.getElementById("tab-login").classList.toggle("active", tab === "login");
  document.getElementById("tab-signup").classList.toggle("active", tab === "signup");
  document.getElementById("login-form").classList.toggle("hidden", tab !== "login");
  document.getElementById("signup-form").classList.toggle("hidden", tab !== "signup");
  document.getElementById("auth-error").classList.add("hidden");
}

function switchMainView(view) {
  const isChat = view === "chat";
  document.getElementById("nav-chat").classList.toggle("active", isChat);
  document.getElementById("nav-explore").classList.toggle("active", !isChat);
  document.getElementById("view-chat").classList.toggle("hidden", !isChat);
  document.getElementById("view-explore").classList.toggle("hidden", isChat);
  if (!isChat) loadExploreRestaurants();
}

async function demoLogin(email) {
  try {
    const data = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password: "twiggy123" }),
    });
    onAuthenticated(data.token, data.user);
  } catch (err) {
    showAuthError(err.message);
  }
}

async function handleLogin(e) {
  e.preventDefault();
  try {
    const data = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({
        email: document.getElementById("login-email").value,
        password: document.getElementById("login-password").value,
      }),
    });
    onAuthenticated(data.token, data.user);
  } catch (err) {
    showAuthError(err.message);
  }
}

async function handleSignup(e) {
  e.preventDefault();
  const allergens = document.getElementById("su-allergens").value
    .split(",").map(s => s.trim()).filter(Boolean);
  try {
    const data = await api("/api/auth/signup", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("su-name").value,
        email: document.getElementById("su-email").value,
        password: document.getElementById("su-password").value,
        city: document.getElementById("su-city").value,
        address: document.getElementById("su-address").value,
        diet: document.getElementById("su-diet").value,
        allergens,
        default_budget: parseInt(document.getElementById("su-budget").value, 10) || 500,
      }),
    });
    onAuthenticated(data.token, data.user);
  } catch (err) {
    showAuthError(err.message);
  }
}

function logout() {
  localStorage.removeItem("twiggy_token");
  authToken = "";
  currentUser = null;
  if (orderStream) orderStream.close();
  document.getElementById("app-shell").classList.add("hidden");
  document.getElementById("auth-screen").classList.remove("hidden");
}

async function onAuthenticated(token, user) {
  authToken = token;
  currentUser = user;
  localStorage.setItem("twiggy_token", token);
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");

  renderProfileHeader();
  await Promise.all([loadSuggestions(), loadCart(), loadOrders(), loadChatHistory()]);
  connectOrderSSE();

  const params = new URLSearchParams(window.location.search);
  if (params.get("group")) openGroupModal(params.get("group"));
}

function renderProfileHeader() {
  const allergens = (currentUser.allergens || []).length ? currentUser.allergens.join(", ") : "none";
  document.getElementById("user-profile-badges").innerHTML = `
    <span class="profile-badge">📍 ${escapeHtml(currentUser.city)}</span>
    <span class="profile-badge safe">🛡️ ${escapeHtml(currentUser.diet.toUpperCase())}</span>
    <span class="profile-badge warn">🚫 ${escapeHtml(allergens)}</span>
    <span class="profile-badge">₹${currentUser.default_budget} budget</span>
  `;

  document.getElementById("pf-city").value = currentUser.city;
  document.getElementById("pf-diet").value = currentUser.diet;
  document.getElementById("pf-budget").value = currentUser.default_budget;
  document.getElementById("pf-address").value = currentUser.address;
  document.getElementById("pf-allergens").value = (currentUser.allergens || []).join(", ");
}

async function handleUpdateProfile(e) {
  e.preventDefault();
  const allergens = document.getElementById("pf-allergens").value
    .split(",").map(s => s.trim()).filter(Boolean);
  const data = await api("/api/profile", {
    method: "PATCH",
    body: JSON.stringify({
      city: document.getElementById("pf-city").value,
      diet: document.getElementById("pf-diet").value,
      default_budget: parseInt(document.getElementById("pf-budget").value, 10) || 500,
      address: document.getElementById("pf-address").value,
      allergens,
    }),
  });
  currentUser = data.user;
  renderProfileHeader();
  loadSuggestions();
  closeModal("profile-modal");
  showToast("Profile & safety guardrails updated!", "success");
}

async function loadSuggestions() {
  try {
    const data = await api("/api/suggestions");
    const bar = document.getElementById("suggestions-bar");
    const pick = data.picks?.[0];
    bar.innerHTML = `
      <div><strong>✨ ${escapeHtml(data.slot)}</strong> · ${pick ? `Try <em>${escapeHtml(pick.dish_name)}</em> from ${escapeHtml(pick.restaurant_name)} (₹${pick.price}, ~${pick.eta}m)` : escapeHtml(data.suggested_prompt)}</div>
      <button class="chip" onclick="sendQuick('${escapeAttr(data.suggested_prompt)}')">Order This</button>
    `;
  } catch (_) { }
}

/* --- Visual Restaurant & Menu Explorer --- */
function debouncedExplore() {
  clearTimeout(exploreTimer);
  exploreTimer = setTimeout(loadExploreRestaurants, 250);
}

async function loadExploreRestaurants() {
  const container = document.getElementById("explore-content");
  const q = document.getElementById("explore-search").value.trim();
  const cuisine = document.getElementById("explore-cuisine").value;
  const openOnly = document.getElementById("explore-open-only").checked;

  const params = new URLSearchParams({ limit: "18", open_only: String(openOnly) });
  if (q) params.set("query", q);
  if (cuisine) params.set("cuisine", cuisine);

  try {
    const data = await api(`/api/restaurants?${params.toString()}`);
    if (!data.restaurants.length) {
      container.innerHTML = `<p class="muted">No matching restaurants found in ${escapeHtml(currentUser.city)}. Try clearing filters.</p>`;
      return;
    }
    container.innerHTML = `<div class="rest-grid">` + data.restaurants.map(r => `
      <div class="rest-card" onclick="openRestaurantMenu('${r.id}')">
        <div class="rest-top">
          <div class="rest-name">${escapeHtml(r.name)}</div>
          <span class="rating-tag">★ ${r.rating}</span>
        </div>
        <div class="muted">${escapeHtml(r.cuisine)} · ~${r.estimated_eta_minutes} mins · ${r.distance_km} km</div>
        <div class="muted" style="font-size:0.8rem;">${escapeHtml(r.description)}</div>
        <div style="margin-top:auto;display:flex;gap:0.4rem;flex-wrap:wrap;">
          <span class="pill ${r.is_open ? "safe" : "danger"}">${r.is_open ? "Open" : "Closed"}</span>
          ${r.injection_sanitized ? `<span class="pill warn">🛡️ Injection Sanitized</span>` : ""}
        </div>
      </div>
    `).join("") + `</div>`;
  } catch (err) {
    container.innerHTML = `<p class="muted">Failed to load restaurants: ${escapeHtml(err.message)}</p>`;
  }
}

async function openRestaurantMenu(restaurantId) {
  const container = document.getElementById("explore-content");
  container.innerHTML = `<p class="muted">Loading menu…</p>`;
  try {
    const data = await api(`/api/restaurants/${restaurantId}/menu`);
    const r = data.restaurant;
    const rows = data.dishes.map(d => {
      const vegIcon = d.veg_type === "veg" ? "🟢" : (d.veg_type === "egg" ? "🟡" : "🔴");
      const spice = d.spice_level > 0 ? "🌶️".repeat(Math.min(3, Math.ceil(d.spice_level / 2))) : "Mild";
      const safeTag = d.safe_for_user
        ? `<span class="pill safe">Safe for you</span>`
        : `<span class="pill danger">Blocked: ${escapeHtml(d.allergen_conflicts.length ? d.allergen_conflicts.join(", ") : d.diet_note || "Closed")}</span>`;
      return `
        <div class="dish-row ${d.safe_for_user ? "" : "unsafe"}">
          <div>
            <div>${vegIcon} <strong>${escapeHtml(d.name)}</strong> ${d.jain_friendly ? `<span class="pill safe">Jain</span>` : ""}</div>
            <div class="dish-meta">
              <span>₹${d.price}</span> · <span>★ ${d.rating}</span> · <span>${spice} (${d.spice_level}/5)</span> · <span>~${d.delivery_eta_minutes}m</span>
              ${safeTag}
            </div>
          </div>
          <button class="${d.safe_for_user ? "btn-primary" : "btn-ghost danger"}" onclick="addDishFromMenu('${d.id}', '${escapeAttr(d.name)}')">
            ${d.safe_for_user ? "+ Add" : "Test Guardrail"}
          </button>
        </div>
      `;
    }).join("");

    container.innerHTML = `
      <div class="menu-header">
        <div>
          <button class="btn-ghost" onclick="loadExploreRestaurants()">← Back to Restaurants</button>
          <h3 style="margin:0.5rem 0 0.15rem;">${escapeHtml(r.name)} <span class="rating-tag">★ ${r.rating}</span></h3>
          <div class="muted">${escapeHtml(r.cuisine)} · ${escapeHtml(r.city)} · ${escapeHtml(r.description)}</div>
        </div>
      </div>
      ${rows}
    `;
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function addDishFromMenu(dishId, dishName) {
  try {
    const cart = await api("/api/cart/items", {
      method: "POST",
      body: JSON.stringify({ dish_id: dishId, quantity: 1 }),
    });
    renderCart(cart);
    showToast(`Added ${dishName} to your cart!`, "success");
  } catch (err) {
    showToast(`🛡️ Guardrail Blocked: ${err.message}`, "error");
  }
}

/* --- Genie Chat --- */
async function loadChatHistory() {
  const container = document.getElementById("chat-messages");
  container.innerHTML = "";
  const data = await api("/api/chat/history");
  if (!data.messages.length) {
    appendAssistantBubble(
      `Hi ${currentUser.name.split(" ")[0]}! I'm **Twiggy Genie**. Tell me what you're craving in English or Hinglish — I automatically protect your **${currentUser.diet}** diet and block **${(currentUser.allergens || []).join(", ") || "no"}** allergens in code.`,
      []
    );
    return;
  }
  for (const m of data.messages) {
    if (m.role === "user") appendUserBubble(m.content);
    else appendAssistantBubble(m.content, m.tool_calls || []);
  }
}

function appendUserBubble(text) {
  const el = document.createElement("div");
  el.className = "msg user";
  el.textContent = text;
  const box = document.getElementById("chat-messages");
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
}

function renderTraceGroupHtml(traces) {
  if (!traces || !traces.length) return "";
  const totalMs = traces.reduce((s, t) => s + (t.latency_ms || 0), 0).toFixed(1);
  const items = traces.map(t => `
    <details class="trace-item">
      <summary>
        <span><code>${escapeHtml(t.tool)}</code> · ${escapeHtml(t.summary || "")}</span>
        <span class="trace-badge ${t.ok ? "" : "fail"}">${t.ok ? "OK" : t.error_code || "BLOCKED"} · ${t.latency_ms}ms</span>
      </summary>
      <pre class="trace-args">${escapeHtml(JSON.stringify(t.args || {}, null, 2))}</pre>
    </details>
  `).join("");
  return `
    <details class="trace-group">
      <summary>
        <span>🔧 Used ${traces.length} MCP tool${traces.length > 1 ? "s" : ""} (${traces.map(t => t.tool).join(" → ")})</span>
        <span>${totalMs}ms ▾</span>
      </summary>
      <div class="trace-list">${items}</div>
    </details>
  `;
}

function buildInlineActionsHtml(text) {
  if (text.includes("Confirmation ID:")) {
    const isHighVal = text.includes("High-Value Guardrail");
    return `
      <div class="msg-actions">
        <button class="action-btn ${isHighVal ? "warn" : "confirm"}" onclick="sendQuick('yes')">
          ${isHighVal ? "⚠️ Review High-Value (>₹2,000)" : "✅ Yes, Place Order"}
        </button>
        <button class="action-btn" onclick="sendQuick('make it two')">➕ Make it 2</button>
        <button class="action-btn" onclick="sendQuick('swap for something less spicy')">🌶️ Swap Less Spicy</button>
        <button class="action-btn" onclick="sendQuick('no')">✖ Cancel</button>
      </div>
    `;
  }
  if (text.includes("over ₹2,000") && text.includes("yes, confirm")) {
    return `
      <div class="msg-actions">
        <button class="action-btn confirm" onclick="sendQuick('yes, confirm')">✅ Confirm &amp; Place High-Value Order</button>
        <button class="action-btn" onclick="sendQuick('no')">✖ Cancel</button>
      </div>
    `;
  }
  return "";
}

function formatMarkdownLite(text) {
  return escapeHtml(text)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\*(.+?)\*/g, "<em>$1</em>")
    .replace(/`(.+?)`/g, "<code>$1</code>")
    .replace(/\n/g, "<br/>");
}

function appendAssistantBubble(text, traces = []) {
  const el = document.createElement("div");
  el.className = "msg assistant";
  el.innerHTML = renderTraceGroupHtml(traces) + `<div class="reply-text">${formatMarkdownLite(text)}</div>` + buildInlineActionsHtml(text);
  const box = document.getElementById("chat-messages");
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

function appendSystemEvent(text) {
  const el = document.createElement("div");
  el.className = "msg system-event";
  el.innerHTML = text;
  const box = document.getElementById("chat-messages");
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
}

async function sendQuick(text) {
  switchMainView("chat");
  document.getElementById("chat-input").value = "";
  await sendChatMessage(text);
}

async function handleSendMessage(e) {
  e.preventDefault();
  const input = document.getElementById("chat-input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await sendChatMessage(text);
}

async function sendChatMessage(text) {
  appendUserBubble(text);
  const bubble = appendAssistantBubble("Thinking…", []);
  const traceWrap = document.createElement("div");
  const textWrap = document.createElement("div");
  textWrap.className = "reply-text";
  const actionsWrap = document.createElement("div");
  bubble.innerHTML = "";
  bubble.appendChild(traceWrap);
  bubble.appendChild(textWrap);
  bubble.appendChild(actionsWrap);

  const sendBtn = document.getElementById("send-btn");
  sendBtn.disabled = true;
  const collectedTraces = [];

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${authToken}`,
      },
      body: JSON.stringify({ message: text }),
    });

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let fullText = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const events = buffer.split("\n\n");
      buffer = events.pop() || "";

      for (const raw of events) {
        const lines = raw.split("\n");
        let evType = "message";
        let dataStr = "";
        for (const l of lines) {
          if (l.startsWith("event: ")) evType = l.slice(7).trim();
          else if (l.startsWith("data: ")) dataStr += l.slice(6);
        }
        if (!dataStr) continue;
        const payload = JSON.parse(dataStr);

        if (evType === "tool_call") {
          collectedTraces.push(payload);
          traceWrap.innerHTML = renderTraceGroupHtml(collectedTraces);
        } else if (evType === "token") {
          fullText += payload.text;
          textWrap.innerHTML = formatMarkdownLite(fullText);
        } else if (evType === "done") {
          actionsWrap.innerHTML = buildInlineActionsHtml(payload.reply || fullText);
          renderCart(payload.cart);
          if (payload.order) {
            loadOrders();
            showToast(`Order ${payload.order.order_id} placed! Watching live updates.`, "success");
          }
          if (ttsEnabled && payload.reply) speakText(payload.reply);
        }
        const box = document.getElementById("chat-messages");
        box.scrollTop = box.scrollHeight;
      }
    }
  } catch (err) {
    textWrap.textContent = `Error: ${err.message}`;
  } finally {
    sendBtn.disabled = false;
  }
}

/* Live Cart */
async function loadCart() {
  const cart = await api("/api/cart");
  renderCart(cart);
}

function renderCart(cart) {
  const el = document.getElementById("cart-content");
  const badge = document.getElementById("cart-guardrail-badge");

  if (!cart || cart.empty) {
    el.innerHTML = `<p class="muted">Your cart is empty. Ask Genie or browse restaurants to add dishes!</p>`;
    badge.className = "pill safe";
    badge.textContent = "Guardrails Active";
    return;
  }

  if (cart.requires_high_value_reconfirm) {
    badge.className = "pill warn";
    badge.textContent = "> ₹2,000 Double-Confirm";
  } else {
    badge.className = "pill safe";
    badge.textContent = "Diet & Allergen Safe";
  }

  const itemsHtml = cart.items.map(it => `
    <div class="cart-item">
      <div>
        <strong>${escapeHtml(it.name)}</strong>
        <div class="muted">₹${it.unit_price_inr} × ${it.quantity} · Spice ${it.spice_level}/5</div>
      </div>
      <div class="qty-ctrl">
        <button class="qty-btn" onclick="updateQty('${it.dish_id}', ${it.quantity - 1})">−</button>
        <span>${it.quantity}</span>
        <button class="qty-btn" onclick="updateQty('${it.dish_id}', ${it.quantity + 1})">+</button>
      </div>
    </div>
  `).join("");

  el.innerHTML = `
    <div class="muted"><strong>${escapeHtml(cart.restaurant.name)}</strong> · ${escapeHtml(cart.restaurant.city)}</div>
    ${itemsHtml}
    <div class="cart-totals">
      <div>Subtotal: ₹${cart.subtotal_inr} · Delivery: ₹${cart.delivery_fee_inr}</div>
      <div>Estimated ETA: ~${cart.estimated_eta_minutes} mins</div>
      <div class="grand">Total: ₹${cart.total_inr}</div>
    </div>
    <div class="cart-actions">
      <button class="btn-primary" onclick="sendQuick('show cart')">Preview &amp; Confirm</button>
      <button class="btn-ghost danger" onclick="clearCart()">Clear</button>
    </div>
  `;
}

async function updateQty(dishId, qty) {
  const cart = await api("/api/cart/items", {
    method: "PATCH",
    body: JSON.stringify({ dish_id: dishId, quantity: qty }),
  });
  renderCart(cart);
}

async function clearCart() {
  const cart = await api("/api/cart", { method: "DELETE" });
  renderCart(cart);
  showToast("Cart cleared");
}

/* Live Orders + SSE Push (G3) */
async function loadOrders() {
  const data = await api("/api/orders");
  const el = document.getElementById("orders-content");
  if (!data.orders.length) {
    el.innerHTML = `<p class="muted">No orders yet. Confirm a preview in chat to watch live status updates.</p>`;
    return;
  }
  el.innerHTML = data.orders.slice(0, 4).map(o => {
    const idx = ORDER_STAGES.indexOf(o.status);
    const cancelled = o.status === "CANCELLED";
    const bars = ORDER_STAGES.map((st, i) => {
      const cls = cancelled ? "cancelled" : (i <= idx ? "done" : "");
      return `<div class="step-bar ${cls}" title="${st}"></div>`;
    }).join("");
    const canCancel = !cancelled && idx < 3;
    return `
      <div class="order-card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong>${escapeHtml(o.order_id)}</strong>
          <span class="pill ${cancelled ? "warn" : "safe"}">${escapeHtml(o.status)}</span>
        </div>
        <div class="muted">${escapeHtml(o.restaurant_name)} · ₹${o.total_inr} · ETA ${o.eta_minutes}m</div>
        <div class="order-steps">${bars}</div>
        ${canCancel ? `<button class="btn-ghost danger" style="font-size:0.76rem;padding:0.25rem 0.55rem;" onclick="cancelOrder('${o.order_id}')">Cancel Order</button>` : ""}
      </div>
    `;
  }).join("");
}

async function cancelOrder(orderId) {
  await api(`/api/orders/${orderId}/cancel`, { method: "POST" });
  loadOrders();
  showToast(`Order ${orderId} cancelled`);
}

function connectOrderSSE() {
  if (orderStream) orderStream.close();
  const badge = document.getElementById("sse-status");
  orderStream = new EventSource(`/api/stream/orders?token=${encodeURIComponent(authToken)}`);
  orderStream.addEventListener("connected", () => {
    badge.className = "pill safe";
    badge.textContent = "SSE Live";
  });
  orderStream.addEventListener("order_status", (ev) => {
    const data = JSON.parse(ev.data);
    appendSystemEvent(`🛵 <strong>${escapeHtml(data.order_id)}</strong> (${escapeHtml(data.restaurant_name)}): <strong>${escapeHtml(data.status)}</strong> — ${escapeHtml(data.note)}`);
    loadOrders();
  });
  orderStream.onerror = () => {
    badge.className = "pill warn";
    badge.textContent = "Reconnecting";
  };
}

/* Voice Ordering (Bonus) */
function toggleVoiceInput() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    showToast("Voice input works in Chrome or Edge.", "error");
    return;
  }
  const btn = document.getElementById("mic-btn");
  if (isListening && recognition) {
    recognition.stop();
    return;
  }
  recognition = new SR();
  recognition.lang = "en-IN";
  recognition.onstart = () => { isListening = true; btn.classList.add("active"); showToast("Listening… speak your order"); };
  recognition.onend = () => { isListening = false; btn.classList.remove("active"); };
  recognition.onresult = (e) => {
    const transcript = e.results[0][0].transcript;
    sendChatMessage(transcript);
  };
  recognition.start();
}

function toggleTTS() {
  ttsEnabled = !ttsEnabled;
  const btn = document.getElementById("tts-btn");
  btn.textContent = ttsEnabled ? "🔊" : "🔇";
  btn.classList.toggle("active", ttsEnabled);
  showToast(ttsEnabled ? "Spoken replies ON" : "Spoken replies OFF");
}

function speakText(text) {
  if (!("speechSynthesis" in window)) return;
  const clean = text.replace(/[*`#⚠️🛡️]/g, "").slice(0, 260);
  window.speechSynthesis.cancel();
  window.speechSynthesis.speak(new SpeechSynthesisUtterance(clean));
}

/* MCP Modal */
function openMcpModal() {
  const origin = window.location.origin;
  const cfg = {
    mcpServers: {
      "twiggy-genie": {
        url: `${origin}/mcp`,
        headers: { Authorization: `Bearer ${authToken}` },
      },
    },
  };
  document.getElementById("mcp-config-box").textContent = JSON.stringify(cfg, null, 2);
  openModal("mcp-modal");
}

function copyMcpConfig() {
  navigator.clipboard.writeText(document.getElementById("mcp-config-box").textContent);
  showToast("MCP config copied to clipboard!", "success");
}

/* Group Orders Modal (Bonus) */
async function openGroupModal(existingCode = null) {
  openModal("group-modal");
  const body = document.getElementById("group-body");
  if (!existingCode) {
    body.innerHTML = `
      <p class="muted">Create a shared Group Order link so friends can add their dishes to one cart.</p>
      <label>Group Order Title<input id="gc-title" value="Team Lunch Order" /></label>
      <button class="btn-primary" onclick="createGroupCart()">Create Shareable Group Link</button>
    `;
    return;
  }
  await renderGroupCart(existingCode);
}

async function createGroupCart() {
  const title = document.getElementById("gc-title").value || "Team Lunch Order";
  const gc = await api("/api/group-carts", { method: "POST", body: JSON.stringify({ title }) });
  await renderGroupCart(gc.code);
}

async function renderGroupCart(code) {
  const gc = await api(`/api/group-carts/${code}`);
  const link = `${window.location.origin}/?group=${gc.code}`;
  const items = gc.items.map(i => `<li><strong>${escapeHtml(i.participant_name)}</strong>: ${i.quantity}× ${escapeHtml(i.dish_name)} (₹${i.line_total_inr})</li>`).join("");
  document.getElementById("group-body").innerHTML = `
    <p><strong>${escapeHtml(gc.title)}</strong> · Code: <code>${gc.code}</code></p>
    <p class="muted">Share link: <a href="${link}" style="color:var(--accent);">${link}</a></p>
    <ul>${items || "<li class='muted'>No items added yet.</li>"}</ul>
    <p><strong>Group Subtotal: ₹${gc.subtotal_inr}</strong></p>
    <div class="form-grid">
      <label>Your Name<input id="g-name" placeholder="Friend's name" /></label>
      <label>Dish ID (e.g. D0001)<input id="g-dish" placeholder="D0001" /></label>
    </div>
    <button class="btn-primary" onclick="addGroupItem('${gc.code}')">Add Dish to Group Order</button>
  `;
}

async function addGroupItem(code) {
  try {
    await api(`/api/group-carts/${code}/items`, {
      method: "POST",
      body: JSON.stringify({
        participant_name: document.getElementById("g-name").value || "Friend",
        dish_id: document.getElementById("g-dish").value.trim(),
        quantity: 1,
      }),
    });
    await renderGroupCart(code);
    showToast("Added to group order!", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

function openModal(id) { document.getElementById(id).classList.remove("hidden"); }
function closeModal(id) { document.getElementById(id).classList.add("hidden"); }
function escapeHtml(str) { return String(str || "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function escapeAttr(str) { return String(str || "").replace(/'/g, "\\'"); }

/* Auto-restore session if token exists */
(async function init() {
  if (!authToken) return;
  try {
    const data = await api("/api/profile");
    onAuthenticated(authToken, data.user);
  } catch (_) {
    localStorage.removeItem("twiggy_token");
    authToken = "";
  }
})();
