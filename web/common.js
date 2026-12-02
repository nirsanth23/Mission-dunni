// Shared helpers: API client, DOM utilities, session handling.
const TOKEN_KEY = "unibots_token";

function getToken() {
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
}
function setToken(t) {
  try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch {}
}

async function api(path, { method = "GET", body } = {}) {
  const headers = {};
  const token = getToken();
  if (token) headers.Authorization = "Bearer " + token;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  let res;
  try {
    res = await fetch(window.UNIBOTS_API + path, {
      method, headers, body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error("Cannot reach the server");
  }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && token && path !== "/api/login") {
    setToken(null);
    location.href = "index.html";
    throw new Error("Session expired");
  }
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "Request failed";
    throw new Error(detail);
  }
  return data;
}

// Build elements without innerHTML so server-provided text can never run as markup.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) node.append(c instanceof Node ? c : document.createTextNode(c ?? ""));
  return node;
}

function toast(message, isError = false) {
  const t = el("div", { class: "toast" + (isError ? " error" : "") }, message);
  document.body.append(t);
  setTimeout(() => t.remove(), isError ? 6000 : 3000);
}

async function guard(fn, button) {
  if (button) button.disabled = true;
  try { return await fn(); }
  catch (e) { toast(e.message, true); }
  finally { if (button) button.disabled = false; }
}

function stateBadge(state) {
  return el("span", { class: "badge " + state }, state);
}

async function logout() {
  try { await api("/api/logout", { method: "POST" }); } catch {}
  setToken(null);
  location.href = "index.html";
}
