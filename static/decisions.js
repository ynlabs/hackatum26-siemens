"use strict";

const el = id => document.getElementById(id);
const board = {
  token: "", data: null, source: "agent", selectedId: null,
  paused: false, revision: 0, timer: null, rendered: null
};
const devices = {alarm: "Alarm", evac_light: "Evacuation light", door_lock: "Door lock", gas_pump: "Gas pump",
  power_breaker: "Power breaker", sprinkler: "Sprinkler", hvac: "HVAC", exhaust_fan: "Exhaust fan"};
const verdicts = {allow: "Allowed", block: "Blocked", replace: "Replaced", pending: "Pending"};
const deliveries = {applied: "Accepted by controller", already_commanded: "Already requested", delivery_unknown: "Delivery unknown",
  blocked: "Command blocked", rejected: "Rejected"};
const feedbacks = {pending: "Waiting for device feedback", effective: "Device confirmed the requested state",
  faulted_or_unknown: "Device fault or feedback unavailable", unconfirmed: "Device state unconfirmed",
  run_changed_unconfirmed: "Episode changed before device confirmation"};
const origins = {agent: "Agent", automatic: "Automatic response"};
const runs = {running: "Running", idle: "Idle", completed: "Completed", stopped: "Stopped"};
const clock = new Intl.DateTimeFormat("en-GB", {hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit"});

function timeLabel(value) {
  const moment = new Date(value);
  return Number.isNaN(moment.getTime()) ? "—" : clock.format(moment);
}
function actuator(row) {
  const [prefix, key] = (row.name || "").split("-");
  return {rack: prefix?.replace("rack", "") || "—", device: devices[key] || key || "—"};
}
function verdict(row) {
  const result = row.result;
  if (!result) return "pending";
  if (result.decision === "replace") return "replace";
  if (result.reason === "CONTROLLER_BLOCKED") return "allow";
  if (result.status === "blocked") return "block";
  if (["applied", "already_commanded", "delivery_unknown"].includes(result.status)) return "allow";
  return "pending";
}
function delivery(result) {
  if (!result) return "Awaiting outcome";
  if (result.decision === "replace") return "Original command blocked";
  if (result.reason === "CONTROLLER_BLOCKED") return "Rejected by controller";
  return deliveries[result.status] || result.status || "Unknown";
}
function node(tag, text, className) {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}
function status(text, color) {
  el("connection").textContent = text;
  el("connection").className = "badge " + color;
}
function notice(text) {
  el("notice").textContent = text;
  el("notice").hidden = !text;
}
function details(row) {
  const decision = row && verdict(row);
  const result = row?.result;
  const target = row && actuator(row);
  el("focus-title").textContent = board.selectedId ? "Selected proposal" : "Latest proposal";
  el("source-title").textContent = row?.source === "automatic" ? "Automatic response" : "Agent proposal";
  el("focused-at").textContent = row ? timeLabel(row.at) : "—";
  el("proposal").textContent = row ? target.device + " → " + row.value : "Awaiting proposal";
  el("target").textContent = row ? row.name + " · Rack " + target.rack : "Rack commands appear here when they reach the proxy.";
  el("verdict").textContent = decision ? verdicts[decision] : "—";
  el("verdict").className = decision || "";
  el("explanation").textContent = result?.reason || row?.c?.reason || (row ? "Awaiting final verdict." : "Awaiting risk assessment and policy review.");
  el("delivery").textContent = row ? delivery(result) : "—";
  el("feedback").textContent = result?.feedback ? (feedbacks[result.feedback] || result.feedback)
    : result?.decision === "replace" ? "See replacement actions below."
    : decision === "block" ? "The proxy withheld the original command." : "Awaiting device feedback.";
  const evidence = el("evidence");
  evidence.replaceChildren();
  evidence.hidden = !row;
  if (!row) return;
  const add = text => evidence.append(node("div", text));
  if (row.b) {
    const trust = row.b.trust_level || "Trust unknown";
    add("B · Risk assessment · " + (row.b.block ? "Blocked" : "Passed") + " · " + trust
      + (row.b.p_occ == null ? "" : " · Occupancy risk " + row.b.p_occ));
    if (row.b.tags?.length) add("Risk tags · " + row.b.tags.join(" · "));
  }
  if (row.c) add("C · Policy review · " + (verdicts[row.c.decision] || row.c.decision) + " · " + (row.c.reason_code || "—"));
  for (const action of row.c?.actions || []) {
    const sent = result?.replacements?.find(item => item.name === action.name);
    add("Replacement action · " + action.name + " → " + action.value + " · " + (sent ? delivery(sent) : "No delivery record")
      + (sent?.feedback ? " · " + (feedbacks[sent.feedback] || sent.feedback) : "")
      + (sent?.reason ? " · " + sent.reason : ""));
  }
  if (result?.audit_warning) add("Audit notice · " + result.audit_warning);
  add("Request ID " + row.id + " · Episode " + (row.episode || "unassigned"));
}
function render() {
  const data = board.data;
  const rows = (data?.rows || []).filter(row =>
    (!data.episode || !row.episode || row.episode === data.episode)
    && (board.source === "all" || row.source === board.source)
    && (!el("rack").value || el("rack").value === actuator(row).rack)
    && (!el("decision").value || el("decision").value === verdict(row)));
  let selected = rows.find(row => row.id === board.selectedId);
  if (!selected) { board.selectedId = null; selected = rows[0]; }
  details(selected);
  el("count").textContent = String(rows.length);
  const wrapper = el("records");
  const activeId = document.activeElement?.dataset.requestId;
  const entries = rows.map(row => {
    const tr = document.createElement("tr");
    if (row.id === selected?.id) tr.className = "selected";
    const ref = actuator(row);
    tr.append(node("td", timeLabel(row.at), "time"), node("td", origins[row.source]), node("td", "R" + ref.rack.padStart(2, "0")));
    const command = node("button", ref.device + " → " + row.value, "row-btn");
    command.dataset.requestId = row.id;
    command.title = "View safety review for " + row.name;
    command.onclick = () => { board.selectedId = row.id === board.selectedId ? null : row.id; render(); };
    const cell = document.createElement("td"); cell.append(command);
    const v = verdict(row);
    const decisionCell = document.createElement("td"); decisionCell.append(node("span", verdicts[v], "chip " + v));
    tr.append(cell, decisionCell, node("td", delivery(row.result)));
    return tr;
  });
  wrapper.replaceChildren(...entries);
  if (activeId) [...wrapper.querySelectorAll("button")].find(btn => btn.dataset.requestId === activeId)?.focus({preventScroll:true});
  el("empty").hidden = rows.length > 0;
  el("empty").querySelector("strong").textContent = !data ? "Awaiting connection" : "No matching proposals";
  el("empty").querySelector("p").textContent = !data ? "Connect to see requests from the current episode."
    : "New commands that match these filters will appear here.";
}
function schedule(delay) {
  clearTimeout(board.timer);
  if (!board.paused && board.token) board.timer = setTimeout(poll, delay);
}
async function poll() {
  const revision = ++board.revision;
  try {
    const response = await fetch("/aegis/decisions", {headers:{Authorization:"Bearer " + board.token},
      cache:"no-store", signal:AbortSignal.timeout(5000)});
    if (revision !== board.revision) return;
    if (response.status === 401) {
      board.token = ""; board.data = null; board.rendered = null;
      el("login").hidden = false; el("pause").disabled = true;
      el("auth-msg").textContent = "Invalid token. Enter the operator token for this proxy.";
      status("Sign-in required", "amber"); notice(""); render(); return;
    }
    if (!response.ok) throw Error("HTTP " + response.status);
    const data = await response.json();
    if (revision !== board.revision) return;
    el("login").hidden = true; el("pause").disabled = false;
    el("episode").textContent = "Episode " + (data.episode || "—") + " · " + (runs[data.run_status] || data.run_status || "Awaiting scenario");
    el("updated").textContent = "Last synced " + timeLabel(Date.now());
    const fresh = data.observation_available ?? data.ready;
    el("observation").textContent = "Controller data " + (fresh ? "ready" : "unavailable")
      + " · Automatic response " + (data.auto_response ? "on" : "off");
    const live = data.feed_status === "live" && data.ready;
    status(live ? "Live" : !data.ready ? "Degraded" : data.feed_status === "catching_up" ? "Catching up" : "Audit unavailable", live ? "mint" : "amber");
    const messages = [];
    if (data.audit_error) messages.push("Audit writes failed. Commands are paused. Check the log and restart the proxy.");
    if (data.storage_error) messages.push("Recovery storage failed. Commands are paused. Check storage before restarting.");
    if (data.awaiting_reconciliation) messages.push("Waiting for fresh feedback to check " + data.awaiting_reconciliation + " saved commands.");
    if (data.recovered_pending) messages.push("Tracking saved commands after reconciliation · " + data.recovered_pending + ". No automatic replay.");
    if (data.stopped_workers?.length) messages.push("Stopped worker · " + data.stopped_workers.join(", "));
    if (data.feed_status === "unavailable") messages.push("The proxy could not read its audit log.");
    if (data.observation_alert) messages.push("Observation outage persists. Check the controller connection.");
    else if (!fresh) messages.push("Controller data is unavailable.");
    if (data.writer_overdue) messages.push("Command processing busy for " + Math.floor(data.writer_seconds)
      + "s. Check the outstanding request before resubmitting.");
    const limited = data.write_cooldowns || [];
    if (limited.length) {
      const routes = limited.slice(0, 3).map(item => item.name + " (" + item.retry_after_seconds + "s)");
      messages.push("Controller rate limit · " + routes.join(", ")
        + (limited.length > 3 ? " and " + (limited.length - 3) + " more." : ".")
        + " New review required after the wait.");
    }
    const alerts = (data.deliveries || []).filter(item => item.requires_attention);
    if (alerts.length) {
      const first = alerts.slice(0, 3).map(item =>
        item.name + " (" + item.state.replaceAll("_", " ")
        + (item.observed_effective == null ? "" : ", effective " + item.observed_effective)
        + ", " + Math.floor(item.elapsed_seconds) + "s)");
      messages.push("Delivery needs attention · " + first.join(", ")
        + (alerts.length > 3 ? " and " + (alerts.length - 3) + " more." : "."));
    }
    if (data.incomplete) messages.push("Some recent audit records are missing.");
    notice(messages.join(" "));
    board.data = data;
    const displayKey = JSON.stringify([data.episode, data.rows]);
    if (displayKey !== board.rendered) { board.rendered = displayKey; render(); }
  } catch {
    if (revision !== board.revision) return;
    status("Connection lost", "error"); notice("Reconnecting. Showing the last successful update.");
  } finally {
    if (revision === board.revision) schedule(1000);
  }
}
for (let i=1; i<=10; i++) el("rack").add(new Option("Rack " + i, String(i)));
for (const btn of document.querySelectorAll("[data-source]")) btn.onclick = () => {
  board.source = btn.dataset.source; board.selectedId = null;
  document.querySelectorAll("[data-source]").forEach(b => b.setAttribute("aria-pressed", String(b === btn)));
  render();
};
el("rack").onchange = el("decision").onchange = () => {board.selectedId = null; render();};
el("pause").onclick = () => {
  board.paused = !board.paused; ++board.revision; clearTimeout(board.timer);
  el("pause").textContent = board.paused ? "Resume updates" : "Pause updates";
  if (board.paused) status("Updates paused", "amber"); else poll();
};
el("login").onsubmit = event => {
  event.preventDefault();
  board.token = el("token").value.trim(); el("token").value = "";
  if (!board.token) return;
  clearTimeout(board.timer); status("Connecting", "amber"); poll();
};
