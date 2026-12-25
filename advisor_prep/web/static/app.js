/* Open P2P web front end. The Python package is still advisor-prep. Plain JavaScript, no build step. */
"use strict";

const app = document.getElementById("app");
const state = { config: null, cache: new Map(), queue: null, queueWanted: 100 };

const QUEUE_PAGE_SIZE = 100;
const QUEUE_PAGE_MAX = 500;
const POLL_MS = 1200;
const POLL_MAX_MS = 30000;
const POLL_TIMEOUT_MS = 20000;

// Bumped on every navigation. A screen that awaited something checks its own copy before
// painting, so a late response never lands on the screen the user has moved to (for example
// one patient's chart appearing under another URL).
let navToken = 0;
function screenGuard() {
  const token = navToken;
  return () => token !== navToken;
}

// ------------------------------------------------------------------ theme

const THEME_KEY = "advisor-prep-theme";
const THEMES = [
  { id: "light", label: "Light", desc: "Crisp white cards with high contrast." },
  { id: "sepia", label: "Sepia", desc: "Warm beige paper tones, easier on the eyes." },
  { id: "dark", label: "Dark", desc: "Low-glare dark slate for dim rooms or long shifts." },
];
const VALID_THEMES = new Set(THEMES.map((t) => t.id));

function getTheme() {
  const fromDom = document.documentElement.dataset.theme;
  if (VALID_THEMES.has(fromDom)) return fromDom;
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (VALID_THEMES.has(saved)) return saved;
  } catch {
    // ignore storage errors
  }
  return "light";
}

function syncThemeButtons(theme) {
  document.querySelectorAll("[data-theme-choice]").forEach((el) => {
    const on = el.dataset.themeChoice === theme;
    el.classList.toggle("on", on);
    el.setAttribute("aria-pressed", on ? "true" : "false");
  });
}

function applyTheme(theme, persist = true) {
  const next = VALID_THEMES.has(theme) ? theme : "light";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch {
      // ignore storage errors
    }
  }
  syncThemeButtons(next);
}

document.querySelectorAll("#topbar [data-theme-choice]").forEach((btn) => {
  btn.addEventListener("click", () => applyTheme(btn.dataset.themeChoice));
});
applyTheme(getTheme(), false);

// ------------------------------------------------------------------ utilities

const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

// The request never got a usable answer: offline, server down, or timed out.
class NetworkError extends TypeError {}

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
  if ((init.method || "GET").toUpperCase() !== "GET") {
    // The server requires this on update actions so a form on another site cannot post them.
    init.headers["X-Open-P2P"] = "1";
  }
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  if (opts.timeout) init.signal = AbortSignal.timeout(opts.timeout);
  let res;
  try {
    res = await fetch(path, init);
  } catch (e) {
    throw new NetworkError(e.message);
  }
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    if (res.ok) throw new NetworkError(e.message);
  }
  if (res.status === 401 && path !== "/api/login") {
    state.config = null;
    location.hash = "#/login";
    throw new ApiError(401, "Sign in required");
  }
  if (!res.ok) {
    throw new ApiError(res.status, (data && data.detail) || `Request failed (${res.status})`);
  }
  return data;
}

let toastTimer = null;
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 2200);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  toast("Copied");
}

function fmtDay(iso) {
  const d = new Date(`${iso}T00:00:00`);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

function fmtTime(iso) {
  return iso ? iso.replace("T", " ").slice(0, 16) : "";
}

function factLink(text, ids) {
  if (!ids || !ids.length) return esc(text);
  return `<span class="factlink" role="button" tabindex="0" data-facts="${esc(ids.join(","))}">${esc(text)}</span>`;
}

function sentenceList(sentences, emptyText = "None documented.") {
  if (!sentences || !sentences.length) return `<p class="none">${esc(emptyText)}</p>`;
  return `<ul class="section-list">${sentences.map((s) => `<li>${factLink(s.text, s.fact_ids)}</li>`).join("")}</ul>`;
}

function refsHtml(refs, references) {
  return (refs || [])
    .filter((r) => references && references[r])
    .map((r) => {
      const e = references[r];
      return `<details class="ref"><summary>Reference: ${esc(e.title)}</summary>
        <div class="ref-body">${esc(e.body)}</div>
        <div class="small muted">${esc(e.status || "")} · ${esc(e.source || "")}</div></details>`;
    })
    .join("");
}

function sectionCard(section, opts = {}) {
  const cls = opts.cls ? ` ${opts.cls}` : "";
  const id = opts.id ? ` id="${esc(opts.id)}"` : "";
  return `<section class="card${cls}"${id} data-section="${esc(section.key)}">
    <h3>${esc(opts.title || section.title)}</h3>
    ${sentenceList(section.sentences, opts.empty)}
    ${refsHtml(section.refs, opts.references)}
  </section>`;
}

function statusPill(status) {
  const label = { ready: "Brief ready", building: "Building", queued: "Queued", error: "Error" }[status] || status;
  return `<span class="pill ${esc(status)}">${esc(label)}</span>`;
}

function chip(rating) {
  return `<span class="chip ${esc(rating)}">${esc(rating)}</span>`;
}

function formatInline(escaped) {
  return escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
}

const CITE_GROUP_RE = /\[((?:\s*(?:ENC|UR|NOTE|MED|VIT|LAB)-\d{1,4}\s*[,;]?)+)\]/g;
const CITE_TAG_RE = /\b(ENC|UR|NOTE|MED|VIT|LAB)-(\d{1,4})\b/g;

function canonicalTag(prefix, num) {
  return `${prefix}-${String(Number(num)).padStart(2, "0")}`;
}

function stripCiteTags(text) {
  return String(text || "")
    .replace(CITE_GROUP_RE, "")
    .replace(CITE_TAG_RE, "")
    .replace(/[ \t]+([.,;:])/g, "$1");
}

// Escaped text -> citation chips. Verified tags open the chart record; unknown tags are flagged red.
function formatCites(escaped, cites) {
  if (!cites) return escaped;
  const verified = cites.verified || {};
  return escaped.replace(CITE_GROUP_RE, " $1").replace(CITE_TAG_RE, (_, prefix, num) => {
    const tag = canonicalTag(prefix, num);
    const info = verified[tag];
    if (info) {
      const title = `${info.label}${info.day ? ` · Day ${info.day}` : ""} — ${info.detail}`;
      return `<button type="button" class="cite" data-tag="${esc(tag)}" title="${esc(title)}">${esc(tag)}</button>`;
    }
    return `<span class="cite bad" data-testid="cite-unknown" title="Not in the patient packet — possible fabricated finding">${esc(tag)} ⚠</span>`;
  });
}

function formatAiText(raw, cites = null) {
  const lines = String(raw || "").replace(/\r\n/g, "\n").split("\n");
  const uncited = new Set((cites && cites.uncited_lines) || []);
  const out = [];
  let inList = false;
  const closeList = () => {
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
  };
  const fmt = (text) => formatCites(formatInline(esc(text)), cites);
  const flag = (trimmed) =>
    uncited.has(trimmed) ? ` class="uncited" title="States a patient finding with no citation tag — verify in the chart"` : "";
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      closeList();
      continue;
    }
    const heading = trimmed.match(/^#{1,4}\s+(.*)$/);
    if (heading) {
      closeList();
      out.push(`<h4>${fmt(heading[1])}</h4>`);
      continue;
    }
    const bullet = trimmed.match(/^[-*•]\s+(.*)$/);
    if (bullet) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li${flag(trimmed)}>${fmt(bullet[1])}</li>`);
      continue;
    }
    closeList();
    out.push(`<p${flag(trimmed)}>${fmt(trimmed)}</p>`);
  }
  closeList();
  return out.join("") || `<p class="none">No response returned.</p>`;
}

function citationBarHtml(cites) {
  if (!cites) return "";
  const ok = Object.keys(cites.verified || {}).length;
  const bad = (cites.unknown || []).length;
  const unc = (cites.uncited_lines || []).length;
  const parts = [`<span class="cite-ok">${ok} tag${ok === 1 ? "" : "s"} verified against the patient packet</span>`];
  if (bad) parts.push(`<span class="cite-badcount">${bad} unknown tag${bad === 1 ? "" : "s"} (${esc(cites.unknown.join(", "))}) — possible fabricated finding</span>`);
  if (unc) parts.push(`<span class="cite-unc">${unc} line${unc === 1 ? "" : "s"} with values but no citation (highlighted)</span>`);
  const level = bad ? "bad" : unc ? "warn" : "ok";
  return `<div class="ai-cite-bar ${level}" data-testid="ai-citation-bar"><strong>Citation check:</strong> ${parts.join(" · ")}</div>`;
}

function citeChip(tag, info, valid) {
  if (valid && info) {
    const title = `${info.label}${info.day ? ` · Day ${info.day}` : ""} — ${info.detail}`;
    return `<button type="button" class="cite" data-tag="${esc(tag)}" title="${esc(title)}">${esc(tag)}</button>`;
  }
  if (!tag) return `<span class="cite bad" data-testid="cite-unknown" title="No citation tag">no tag ⚠</span>`;
  return `<span class="cite bad" data-testid="cite-unknown" title="Not in the patient packet — possible fabricated finding">${esc(tag)} ⚠</span>`;
}

function gapItemsHtml(items, heading) {
  if (!items || !items.length) return "";
  return `<div class="gap-sub">${esc(heading)}</div><ul class="gap-items">${items
    .map(
      (it) => `<li${it.issues.length ? ` class="uncited" title="${esc(it.issues.join("; "))}"` : ""}>${esc(it.text)} ${citeChip(it.tag, it.tag_info, it.valid)}${
        it.issues.length ? `<div class="gap-issue">⚠ ${esc(it.issues.join("; "))}</div>` : ""
      }</li>`,
    )
    .join("")}</ul>`;
}

const GAP_STATUS_CLASS = { DOCUMENTED: "documented", NOT_DOCUMENTED: "not-documented", UNCLEAR: "unclear" };

function urGapsHtml(r) {
  const sm = r.summary;
  const level = sm.needs_review || sm.possibly_missed ? "warn" : "ok";
  const bits = [
    `${sm.total} gap${sm.total === 1 ? "" : "s"}`,
    `${sm.documented} with chart evidence`,
    `${sm.not_documented} not documented`,
    `${sm.unclear} unclear`,
  ];
  if (sm.needs_review) bits.push(`<strong>${sm.needs_review} need your review (highlighted)</strong>`);
  if (sm.possibly_missed) bits.push(`<strong>${sm.possibly_missed} UR line${sm.possibly_missed === 1 ? "" : "s"} possibly missed</strong>`);
  const bar = `<div class="ai-cite-bar ${level}" data-testid="ur-gap-summary"><strong>UR gap check:</strong> ${bits.join(" · ")}</div>`;
  const cards = r.gaps
    .map((g, i) => {
      const src = g.gap_source ? citeChip(g.gap_source, g.gap_source_info, !!g.gap_source_info) : "";
      return `<div class="gap-card${g.needs_review ? " needs-review" : ""}" data-testid="ur-gap-card">
        <div class="gap-head">
          <span class="gap-num">Gap ${i + 1}</span>
          <span class="gap-status ${GAP_STATUS_CLASS[g.status] || "unclear"}" data-testid="ur-gap-status">${esc(g.status_label)}</span>
          ${g.needs_review ? `<span class="gap-review">Needs review</span>` : ""}
        </div>
        <blockquote class="gap-quote">“${esc(g.gap)}” ${src}</blockquote>
        ${gapItemsHtml(g.evidence, "Chart evidence addressing this gap")}
        ${gapItemsHtml(g.other_support, "Other documented support")}
        ${g.verify ? `<div class="gap-verify"><strong>Verify:</strong> ${esc(g.verify)}</div>` : ""}
        ${g.issues.length ? `<ul class="gap-issues">${g.issues.map((x) => `<li>⚠ ${esc(x)}</li>`).join("")}</ul>` : ""}
      </div>`;
    })
    .join("");
  const none = r.gaps.length
    ? ""
    : `<p class="none">${esc(r.no_gaps_reason || "No specific gap was stated in the UR sources.")}</p>`;
  const missed = r.possibly_missed.length
    ? `<div class="gap-card needs-review" data-testid="ur-gap-missed"><div class="gap-head"><span class="gap-num">Possibly missed</span></div>
        <p class="small">These lines in the UR sources read like a gap or denial reason, but the AI did not address them:</p>
        <ul class="gap-items">${r.possibly_missed.map((m) => `<li>“${esc(m.text)}” ${citeChip(m.tag, null, false).replace(" ⚠", "")}</li>`).join("")}</ul>
      </div>`
    : "";
  return `${bar}<div class="ai-body">${none}${cards}${missed}</div>`;
}

const MAP_TIMING = { at_admission: "by the admission decision", later: "written later", unknown: "timing unknown" };

function timingChip(timing) {
  if (!timing) return "";
  return `<span class="map-timing ${esc(timing)}" data-testid="map-timing">${esc(MAP_TIMING[timing] || timing)}</span>`;
}

function aiMedicareMapHtml(r) {
  const sm = r.summary;
  const level = sm.needs_review ? "warn" : "ok";
  const bits = [`${sm.total} items`, `${sm.documented} documented`, `${sm.not_documented} not documented`, `${sm.unclear} unclear`];
  if (sm.needs_review) bits.push(`<strong>${sm.needs_review} need your review (highlighted)</strong>`);
  const bar = `<div class="ai-cite-bar ${level}" data-testid="map-ai-summary"><strong>Evidence map check:</strong> ${bits.join(" · ")}</div>`;
  const cards = r.items
    .map((i) => {
      const quotes = i.evidence.length
        ? `<ul class="gap-items">${i.evidence
            .map(
              (e) => `<li${e.issues.length ? ` class="uncited"` : ""}>“${esc(e.quote)}” ${citeChip(e.tag, e.tag_info, e.valid)} ${e.valid ? timingChip(e.timing) : ""}${
                e.issues.length ? `<div class="gap-issue">⚠ ${esc(e.issues.join("; "))}</div>` : ""
              }</li>`,
            )
            .join("")}</ul>`
        : "";
      return `<div class="gap-card${i.needs_review ? " needs-review" : ""}" data-testid="map-ai-item">
        <div class="gap-head">
          <span class="gap-num">${esc(i.title)}</span>
          <span class="gap-status ${GAP_STATUS_CLASS[i.status] || "unclear"}" data-testid="map-ai-status">${esc(i.status_label)}</span>
          ${i.needs_review ? `<span class="gap-review">Needs review</span>` : ""}
          <span class="small muted">${esc(i.basis)}</span>
        </div>
        ${quotes}
        ${i.verify ? `<div class="gap-verify"><strong>Verify:</strong> ${esc(i.verify)}</div>` : ""}
        ${i.issues.length ? `<ul class="gap-issues">${i.issues.map((x) => `<li>⚠ ${esc(x)}</li>`).join("")}</ul>` : ""}
      </div>`;
    })
    .join("");
  const extra = r.extra_items.length
    ? `<p class="small muted">Ignored items the checklist does not ask for: ${esc(r.extra_items.join(", "))}.</p>`
    : "";
  return `${bar}<div class="ai-body">${cards}${extra}</div>`;
}

function mapEvidenceHtml(e) {
  if (e.context) return `<li class="map-context">${esc(e.text)}</li>`;
  // Notes are shown as the exact quote; MAR, flowsheet and encounter rows as the checked statement.
  const isNote = !!(e.doc_id && e.quote);
  const main = isNote ? `“${esc(e.quote)}”` : esc(e.text);
  const link =
    e.fact_ids && e.fact_ids.length
      ? `<span class="factlink" role="button" tabindex="0" data-facts="${esc(e.fact_ids.join(","))}">${main}</span>`
      : e.doc_id
        ? `<span class="doclink" role="button" tabindex="0" data-doc="${esc(e.doc_id)}" data-quote="${esc(e.quote)}">${main}</span>`
        : main;
  const who = e.practitioner === false ? ` <span class="map-flag">not a practitioner's note</span>` : "";
  const src = [isNote ? e.text : "", e.source_label, e.day ? `Day ${e.day}` : ""].filter(Boolean).join(" · ");
  return `<li><div>${link}</div><div class="map-ev-meta">${esc(src)} ${timingChip(e.timing)}${who}</div></li>`;
}

function medicareMapHtml(m) {
  if (!m) return "";
  const items = m.items
    .map(
      (i) => `<div class="map-item" data-testid="map-item" data-item="${esc(i.id)}">
        <div class="gap-head"><span class="gap-num">${esc(i.title)}</span>
          <span class="gap-status ${GAP_STATUS_CLASS[i.status] || "unclear"}" data-testid="map-status">${esc(i.status_label)}</span>
          <span class="small muted">${esc(i.basis)}</span></div>
        ${i.evidence.length ? `<ul class="map-evidence">${i.evidence.map(mapEvidenceHtml).join("")}</ul>` : ""}
        ${i.note ? `<div class="small muted">${esc(i.note)}</div>` : ""}
      </div>`,
    )
    .join("");
  const ma = m.ma_points.length
    ? `<h3 class="scores-sub">Medicare Advantage call points</h3><ul class="section-list small" data-testid="ma-points">${m.ma_points
        .map((p) => `<li>${esc(p.text)} <span class="muted">(${esc(p.basis)})</span></li>`)
        .join("")}</ul>`
    : "";
  const sources = `42 CFR 412.3 and MBPM Ch. 1 §10${m.payer_type === "medicare_advantage" ? ", plus CMS-4201-F for Medicare Advantage" : ""}`;
  return `<section class="card" data-testid="medicare-map"><h2 style="margin-bottom:4px">Medicare evidence map</h2>
    <p class="small muted" style="margin-bottom:8px">Built by code from a checklist taken from public federal text (${esc(sources)}). It shows what the chart documents and when; it makes no determination. Run <strong>Medicare Evidence Map</strong> in the AI panel to have the notes read for each item; code checks every quote.</p>
    <ul class="section-list small map-timeline" data-testid="map-timeline">${m.timeline.lines.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>
    ${items}${ma}
  </section>`;
}

function renderAiResultBox(outEl, res, payerName, noticeText, testId = "ai-result", caseId = null) {
  const officialTitles = ((res.docs_used && res.docs_used.official) || []).map((d) => d.title);
  const payerTitles = ((res.docs_used && res.docs_used.payer) || []).map((d) => d.title);
  const officialText = officialTitles.length ? officialTitles.join(", ") : "None loaded";
  const payerText = payerTitles.length ? payerTitles.join(", ") : `None on file yet for ${payerName}`;
  const pk = res.packet;
  const packetText = pk
    ? ` · <span title="${esc(pk.notes_omitted.length ? `Left out: ${pk.notes_omitted.join("; ")}` : "All notes included")}">Notes: ${pk.notes_included.length} included${pk.notes_omitted.length ? `, ${pk.notes_omitted.length} left out for length` : ""}</span>`
    : "";
  const flagsHtml =
    res.rule_flags && res.rule_flags.length
      ? `<div class="ai-flags" data-testid="ai-rule-flags"><strong>Safety check flags (${res.rule_flags.length}):</strong><ul>${res.rule_flags
          .map((f) => `<li>${esc(f.message)}</li>`)
          .join("")}</ul></div>`
      : "";
  outEl.innerHTML = `<div class="ai-result" data-testid="${esc(testId)}">
    <div class="ai-result-head">
      <span class="ai-result-title">${esc(res.title)}</span>
      ${res.model ? `<span class="small muted">${esc(res.model)}</span>` : ""}
      <span class="spacer"></span>
      <button class="btn small" type="button" data-ai-copy title="Copies the text without citation tags">Copy</button>
    </div>
    <div class="ai-docs-bar"><strong>Docs checked:</strong> Official: ${esc(officialText)} · Payer: ${esc(payerText)}${packetText}</div>
    <div class="ai-notice">${esc(noticeText)}</div>
    ${
      res.medicare_map
        ? aiMedicareMapHtml(res.medicare_map)
        : res.medicare_map_error
          ? `<div class="ai-cite-bar bad">${esc(res.medicare_map_error)} The raw answer is shown below and was not checked.</div><div class="ai-body">${formatAiText(res.answer)}</div>`
          : res.ur_gaps
        ? urGapsHtml(res.ur_gaps)
        : res.ur_gaps_error
          ? `<div class="ai-cite-bar bad">${esc(res.ur_gaps_error)} The raw answer is shown below and was not checked.</div><div class="ai-body">${formatAiText(res.answer)}</div>`
          : `${citationBarHtml(res.citations)}<div class="ai-body">${formatAiText(res.answer, res.citations)}</div>`
    }
    ${flagsHtml}
  </div>`;
  const copyBtn = outEl.querySelector("[data-ai-copy]");
  if (copyBtn) copyBtn.addEventListener("click", () => copyText(stripCiteTags(res.answer)));
  if (caseId) {
    outEl.querySelectorAll(".cite[data-tag]").forEach((el) =>
      el.addEventListener("click", () => openTagSource(caseId, el.dataset.tag)),
    );
  }
}

// ------------------------------------------------------------------ physiologic scores

function scoreCell(sc) {
  if (!sc) return `<td class="muted small">—</td>`;
  const comps = sc.components
    .map((c) => `${c.name} ${c.value}${c.points === null || c.points === undefined ? "" : ` (${c.at_least ? "≥ " : ""}${c.points})`}`)
    .join(" · ");
  return `<td><strong>${esc(sc.label)}</strong>${sc.at ? ` <span class="muted small">${esc(fmtTime(sc.at).slice(11))}</span>` : ""}
    ${sc.band ? `<div class="small">Risk band: ${esc(sc.band)}</div>` : ""}
    ${sc.note ? `<div class="small">${esc(sc.note)}</div>` : ""}
    <div class="small muted score-comps">${esc(comps)}</div></td>`;
}

function flagsHtml(sc) {
  const flags = sc.flags || [];
  const notDrawn = sc.flags_not_drawn || [];
  const rows = flags
    .map(
      (f) => `<tr data-testid="lab-flag"><th>Day ${f.day}</th>
        <td><strong>${esc(f.label)}</strong> <span class="muted small">${esc(fmtTime(f.at).slice(11))}</span>
          ${f.note ? `<div class="small">${esc(f.note)}</div>` : ""}</td>
        <td>${esc(f.threshold)}<div class="small muted">${esc(f.basis)}</div></td></tr>`,
    )
    .join("");
  const table = rows
    ? `<div class="table-wrap"><table class="scores-table"><thead><tr><th>Day</th><th>Result</th><th>Cutoff and source</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : `<p class="small">None of the checked results crossed a listed cutoff, and none were marked critical by the lab.</p>`;
  const missing = notDrawn.length
    ? `<p class="small muted">Not in the gathered record (so not shown as normal): ${esc(notDrawn.join(", "))}.</p>`
    : "";
  return `<h3 class="scores-sub">Lab threshold flags</h3>${table}${missing}`;
}

function conditionScoresHtml(sc) {
  const list = sc.condition || [];
  if (!list.length) return "";
  const known = (c) => c.points !== null && c.points !== undefined;
  const pts = (c) => (known(c) ? ` (${c.at_least ? "≥ " : ""}${c.points})` : "");
  const block = (cs) => {
    const shown = cs.components.filter((c) => known(c) || c.info);
    const missing = cs.components.filter((c) => !known(c) && !c.info);
    return `<div class="cond-score" data-testid="condition-score">
      <div><strong>${esc(cs.label)}</strong>${cs.band ? ` <span class="small">· ${esc(cs.band)}</span>` : ""}</div>
      <div class="small muted">${esc(cs.basis)}</div>
      ${shown.length ? `<ul class="small cond-comps">${shown.map((c) => `<li>${esc(c.name)}: ${esc(c.value)}${esc(pts(c))}</li>`).join("")}</ul>` : ""}
      ${missing.length ? `<div class="small muted">Unknown, not counted as normal: ${esc(missing.map((c) => c.name).join(", "))}.</div>` : ""}
      ${cs.note ? `<div class="small muted">${esc(cs.note)}</div>` : ""}
    </div>`;
  };
  const groups = [...new Set(list.map((cs) => cs.condition))];
  return groups
    .map((cond) => {
      const items = list.filter((cs) => cs.condition === cond);
      const first = items[0];
      const dx = first.dx_quote ? ` Documented: “${esc(first.dx_quote)}”` : "";
      return `<h3 class="scores-sub">${esc(cond.charAt(0).toUpperCase() + cond.slice(1))} scores</h3>
        <p class="small muted">Shown because a physician documented ${esc(cond)}; ${esc(first.window)}.${dx}</p>
        ${items.map(block).join("")}`;
    })
    .join("");
}

function scoresHtml(sc) {
  const sofa = sc ? sc.sofa || [] : [];
  const hasAny = sc && (sc.news2.length || sc.kdigo.length || sofa.length || sc.notes.length || (sc.flags || []).length || (sc.condition || []).length);
  if (!hasAny) return "";
  const days = [...new Set([...sc.news2, ...sc.kdigo, ...sofa].map((x) => x.day))].sort((a, b) => a - b);
  const cell = (list, d) => scoreCell(list.find((x) => x.day === d));
  const rows = days
    .map((d) => `<tr><th>Day ${d}</th>${cell(sc.news2, d)}${sofa.length ? cell(sofa, d) : ""}${cell(sc.kdigo, d)}</tr>`)
    .join("");
  return `<section class="card" data-testid="scores-card"><h2 style="margin-bottom:4px">Clinical scores and lab flags</h2>
    <p class="small muted" style="margin-bottom:8px">Calculated by code from charted rows. NEWS2 (RCP 2017, SpO2 scale 1): highest set each day; “≥” means some inputs were not charted. SOFA (Sepsis-3 organ dysfunction score): worst value of each organ system each day; renal uses creatinine only. KDIGO AKI: creatinine criteria only, compared with earlier in-stay results. Lab flags: worst result past each published cutoff.</p>
    ${rows ? `<div class="table-wrap"><table class="scores-table"><thead><tr><th>Day</th><th>NEWS2</th>${sofa.length ? "<th>SOFA</th>" : ""}<th>AKI (KDIGO)</th></tr></thead><tbody>${rows}</tbody></table></div>` : ""}
    ${sc.notes.length ? `<ul class="small scores-notes">${sc.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
    ${conditionScoresHtml(sc)}
    ${flagsHtml(sc)}
  </section>`;
}

// ------------------------------------------------------------------ day grid

function statsText(learning, link) {
  const s = learning && learning[link];
  if (!s || !s.presented) return "";
  return `<span class="stats">accepted ${s.accepted}/${s.presented}</span>`;
}

function itemsHtml(items, lineClass, learning) {
  return items
    .map(
      (it) => `<div class="item">
        <div class="item-label">${esc(it.label)}${statsText(learning, it.loc_link)}</div>
        <ul class="lines">${it.lines.map((l) => `<li class="${lineClass}">${factLink(l.text, l.fact_ids)}</li>`).join("")}</ul>
      </div>`,
    )
    .join("");
}

function gridHtml(grid, opts = {}) {
  const rows = grid.rows
    .map((r) => {
      const care = r.inpatient.length
        ? itemsHtml(r.inpatient, "", opts.learning)
        : `<p class="none">No hospital-only care documented.</p>`;
      const weak = itemsHtml(r.weak, "weak-line", opts.learning);
      const lower = itemsHtml(r.lower, "lower-line", opts.learning);
      const other = weak + lower || `<span class="muted small">—</span>`;
      const challenge = r.challenge ? `<div class="challenge">${esc(r.challenge)}</div>` : "";
      return `<tr class="r-${esc(r.rating)}" data-day="${r.day}">
        <td class="day"><div class="day-n">Day ${r.day}</div><div class="day-d">${fmtDay(r.date)} · ${r.midnights} MN</div>
          <div class="markers">${r.markers.map(esc).join("<br>")}</div></td>
        <td>${chip(r.rating)}</td>
        <td>${care}${challenge}</td>
        ${opts.compact ? "" : `<td>${other}</td>`}
      </tr>`;
    })
    .join("");
  return `<table class="grid" data-testid="day-grid">
    <thead><tr><th>Day</th><th>Rating</th><th>Hospital-only care</th>${opts.compact ? "" : "<th>Weak reasons / lower level of care</th>"}</tr></thead>
    <tbody>${rows}</tbody></table>`;
}

// ------------------------------------------------------------------ source dialog

const dialog = document.getElementById("source-dialog");
document.getElementById("source-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (e) => {
  if (e.target === dialog) dialog.close();
});

let dialogSeq = 0;
function dialogGuard() {
  const seq = ++dialogSeq;
  const left = screenGuard();
  return () => left() || seq !== dialogSeq;
}

async function openSource(caseId, ids, index = 0) {
  const stale = dialogGuard();
  const body = document.getElementById("source-body");
  const tabs =
    ids.length > 1
      ? `<div class="src-tabs">${ids
          .map((id, i) => `<button type="button" class="btn small${i === index ? " primary" : ""}" data-src-tab="${i}">Source ${i + 1}</button>`)
          .join("")}</div>`
      : "";
  body.innerHTML = `${tabs}<p class="muted">Loading…</p>`;
  if (!dialog.open) dialog.showModal();
  try {
    const s = await api(`/api/cases/${caseId}/facts/${ids[index]}/source`);
    if (stale()) return;
    const before = esc(s.text.slice(0, s.start));
    const quote = esc(s.text.slice(s.start, s.end));
    const after = esc(s.text.slice(s.end));
    document.getElementById("source-title").textContent = s.label;
    const f = s.fact;
    body.innerHTML = `${tabs}
      <div class="src-meta">Day ${f.hospital_day} · ${esc(fmtTime(f.datetime))} · ${esc(f.category)}
        ${f.loc_label ? ` · ${esc(f.loc_label)} (${esc(f.strength)})` : ""}${s.author ? ` · ${esc(s.author)}` : ""}</div>
      <p style="margin-bottom:10px"><strong>${esc(f.statement)}</strong></p>
      <div class="src-text" data-testid="source-text">${before}<mark id="src-mark">${quote}</mark>${after}</div>`;
    const mark = document.getElementById("src-mark");
    if (mark) mark.scrollIntoView({ block: "center" });
  } catch (e) {
    if (stale()) return;
    body.innerHTML = `${tabs}<p class="err">${esc(e.message)}</p>`;
  }
  body.querySelectorAll("[data-src-tab]").forEach((b) =>
    b.addEventListener("click", () => openSource(caseId, ids, Number(b.dataset.srcTab))),
  );
}

async function openTagSource(caseId, tag) {
  const stale = dialogGuard();
  const body = document.getElementById("source-body");
  document.getElementById("source-title").textContent = tag;
  body.innerHTML = `<p class="muted">Loading…</p>`;
  if (!dialog.open) dialog.showModal();
  try {
    const s = await api(`/api/cases/${caseId}/packet-tags/${encodeURIComponent(tag)}`);
    if (stale()) return;
    document.getElementById("source-title").textContent = `${s.tag} · ${s.label}`;
    body.innerHTML = `<div class="src-meta">${s.day ? `Day ${s.day} · ` : ""}${esc(fmtTime(s.datetime || ""))} · ${esc(s.kind)}</div>
      <p style="margin-bottom:10px"><strong>${esc(s.detail)}</strong></p>
      <div class="src-text" data-testid="source-text">${esc(s.text)}</div>`;
  } catch (e) {
    if (stale()) return;
    body.innerHTML = `<p class="err">${esc(e.message)}</p>`;
  }
}

async function openDocQuote(caseId, docId, quote) {
  const stale = dialogGuard();
  const body = document.getElementById("source-body");
  body.innerHTML = `<p class="muted">Loading…</p>`;
  if (!dialog.open) dialog.showModal();
  try {
    const s = await api(`/api/cases/${caseId}/docs/${encodeURIComponent(docId)}/source?quote=${encodeURIComponent(quote)}`);
    if (stale()) return;
    document.getElementById("source-title").textContent = s.label;
    body.innerHTML = `<div class="src-meta">Day ${s.day} · ${esc(fmtTime(s.datetime))}${s.author ? ` · ${esc(s.author)}` : ""}</div>
      <div class="src-text" data-testid="source-text">${esc(s.text.slice(0, s.start))}<mark id="src-mark">${esc(s.text.slice(s.start, s.end))}</mark>${esc(s.text.slice(s.end))}</div>`;
    const mark = document.getElementById("src-mark");
    if (mark) mark.scrollIntoView({ block: "center" });
  } catch (e) {
    if (stale()) return;
    body.innerHTML = `<p class="err">${esc(e.message)}</p>`;
  }
}

function wireFactLinks(root, caseId) {
  const handler = (e) => {
    const el = e.target.closest(".factlink, .doclink");
    if (!el) return;
    if (e.type === "keydown" && e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();
    if (el.classList.contains("doclink")) openDocQuote(caseId, el.dataset.doc, el.dataset.quote || "");
    else openSource(caseId, el.dataset.facts.split(","));
  };
  root.addEventListener("click", handler);
  root.addEventListener("keydown", handler);
}

// ------------------------------------------------------------------ screens: sign in

function renderLogin() {
  document.getElementById("topbar").hidden = true;
  app.innerHTML = `<div class="login">
    <div class="login-brand">
      <img class="login-logo" src="/static/icon.svg" alt="Open P2P">
      <h1>Open P2P</h1>
    </div>
    <p class="muted" style="margin-bottom:16px">Physician advisor secondary review and peer-to-peer preparation</p>
    <form class="card" id="login-form">
      <div class="field"><label for="u">Username</label><input type="text" id="u" autocomplete="username" required></div>
      <div class="field"><label for="p">Password</label><input type="password" id="p" autocomplete="current-password" required></div>
      <button class="btn primary" type="submit">Sign in</button>
      <p class="err" id="login-err" hidden></p>
      <div class="quick-login" id="quick-login" hidden>
        <p class="small muted" style="margin-bottom:8px">Testing on fake patients?</p>
        <button class="btn" type="button" id="quick-dev-btn" data-testid="quick-dev-login">One-click sign in (Practice Mode)</button>
      </div>
    </form></div>`;
  document.getElementById("u").focus();
  api("/api/auth/info")
    .then((info) => {
      const wrap = document.getElementById("quick-login");
      if (wrap && info && info.synthetic_dev_available) wrap.hidden = false;
    })
    .catch(() => {});
  const quickBtn = document.getElementById("quick-dev-btn");
  if (quickBtn) {
    quickBtn.addEventListener("click", async () => {
      const err = document.getElementById("login-err");
      err.hidden = true;
      quickBtn.disabled = true;
      try {
        await api("/api/login/dev", { method: "POST" });
        state.config = null;
        location.hash = "#/queue";
      } catch (ex) {
        err.textContent = ex.message;
        err.hidden = false;
      } finally {
        quickBtn.disabled = false;
      }
    });
  }
  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = document.getElementById("login-err");
    err.hidden = true;
    try {
      await api("/api/login", {
        method: "POST",
        body: { username: document.getElementById("u").value, password: document.getElementById("p").value },
      });
      state.config = null;
      location.hash = "#/queue";
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
    }
  });
}

async function ensureConfig(force = false) {
  const left = screenGuard();
  if (!state.config || force) state.config = await api("/api/config");
  const c = state.config;
  if (left()) return c;
  document.getElementById("topbar").hidden = false;
  document.getElementById("who").textContent = c.user.display_name;
  document.getElementById("mode-banner").textContent = c.data_mode === "real" ? "" : "Synthetic data only";
  const badge = document.getElementById("ai-badge");
  if (badge) {
    badge.textContent = c.model_label || (c.extractor === "llm" ? "AI active" : "Offline baseline");
    badge.classList.toggle("live", c.extractor === "llm");
  }
  const updateBadge = document.getElementById("update-badge");
  if (updateBadge) updateBadge.hidden = !c.update_available;
  return c;
}

function extractionErrorsHtml(errors) {
  if (!errors || !errors.length) return "";
  return `<section class="warn-banner" data-testid="extraction-errors">
    <strong>AI note extraction hit an error on ${errors.length} note(s).</strong>
    Structured records (MAR, flowsheets, labs) were still included.
    Check <a href="#/settings">Settings</a> and click <em>Re-gather and rebuild</em>.
    <details style="margin-top:6px"><summary class="small" style="cursor:pointer">Details</summary>
      <ul>${errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>
    </details>
  </section>`;
}

function gatherWarningsHtml(warnings) {
  if (!warnings || !warnings.length) return "";
  return `<section class="warn-banner" data-testid="gather-warnings">
    <strong>Some of the chart could not be loaded from Epic (${warnings.length} item(s)).</strong>
    This brief was built without them. Check the chart, or create the case again to retry.
    <details style="margin-top:6px"><summary class="small" style="cursor:pointer">Details</summary>
      <ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
    </details>
  </section>`;
}

function setNav(name) {
  document.querySelectorAll("[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === name));
}

// ------------------------------------------------------------------ screens: queue

function caseRow(r) {
  const ready = r.status === "ready";
  const actions = ready
    ? `<a class="btn small" href="#/case/${r.id}">Review</a>
       <a class="btn small" href="#/case/${r.id}/call">P2P call</a>
       <a class="btn small" href="#/case/${r.id}/log">Log</a>`
    : `<a class="btn small" href="#/case/${r.id}">Open</a>`;
  return `<tr data-case="${esc(r.id)}">
    <td><strong>${esc(r.patient_name)}</strong><div class="small muted">${esc(r.mrn)}</div></td>
    <td>${esc(r.request_type_label)}${r.request_type_confirmed ? "" : ` <span class="small muted">(guess)</span>`}</td>
    <td>${esc(r.payer || "")}</td>
    <td>${r.hospital_day ?? ""}</td>
    <td>${statusPill(r.status)}</td>
    <td>${esc(r.decision || "")}${r.monitoring ? ` <span class="pill">Monitoring</span>` : ""}</td>
    <td class="actions">${actions}</td></tr>`;
}

const queuePath = (limit, before) => `/api/cases?limit=${limit}${before ? `&before=${encodeURIComponent(before)}` : ""}`;
const isPending = (c) => c.status === "queued" || c.status === "building";

// The newest `wanted` rows, in as few requests as the server's page cap allows.
async function fetchQueue(wanted) {
  const data = await api(queuePath(Math.min(wanted, QUEUE_PAGE_MAX)), { timeout: POLL_TIMEOUT_MS });
  while (data.cases.length < wanted && data.next_cursor) {
    const more = await api(queuePath(Math.min(wanted - data.cases.length, QUEUE_PAGE_MAX), data.next_cursor), {
      timeout: POLL_TIMEOUT_MS,
    });
    data.cases.push(...more.cases);
    data.next_cursor = more.next_cursor;
  }
  return data;
}

// Repaints only when something changed, and keeps keyboard focus on the same control.
function paintQueue() {
  const data = state.queue;
  const signature = JSON.stringify(data);
  const shown = app.querySelector("[data-screen=queue]");
  if (shown && shown.queueSignature === signature) return;

  const focused = shown && app.contains(document.activeElement) ? document.activeElement : null;
  const href = focused && focused.getAttribute("href");
  const sameHref = () => [...app.querySelectorAll("a")].filter((a) => a.getAttribute("href") === href);
  const nth = href ? sameHref().indexOf(focused) : -1;
  const focusedId = focused && focused.id;

  const head = `<thead><tr><th>Patient</th><th>Request</th><th>Payer</th><th>Day</th><th>Status</th><th>Decision</th><th></th></tr></thead>`;
  const follow = data.follow_up.length
    ? `<section class="card" data-testid="follow-up"><h2>Follow-up</h2><p class="small muted" style="margin-bottom:8px">Cases you marked Monitoring.</p>
        <table class="table">${head}<tbody>${data.follow_up.map(caseRow).join("")}</tbody></table></section>`
    : "";
  const more = data.next_cursor
    ? `<div class="row" style="margin-top:12px"><button class="btn" type="button" id="show-more" data-testid="show-more">Show more</button>
        <span class="small muted" data-testid="shown-count">Showing ${data.cases.length} of ${data.total}</span></div>`
    : "";
  const list = data.cases.length
    ? `<table class="table" data-testid="queue-table">${head}<tbody>${data.cases.map(caseRow).join("")}</tbody></table>${more}`
    : `<div class="empty">No cases yet. <a href="#/new">Add a case</a>.</div>`;
  app.innerHTML = `<div data-screen="queue"><div class="pagehead"><h1>Queue</h1><span class="sub">${data.total} case(s)</span>
      <div class="actions"><a class="btn primary" href="#/new">New case</a></div></div>
    <div class="stack">${follow}<section class="card">${list}</section></div></div>`;
  app.querySelector("[data-screen=queue]").queueSignature = signature;
  const button = document.getElementById("show-more");
  if (button) button.addEventListener("click", showMore);

  const again = href ? sameHref()[nth] : focusedId && document.getElementById(focusedId);
  if (again) again.focus({ preventScroll: true });
}

// Each load takes a number; only the newest one may replace the rows.
let queueSeq = 0;
let loadingMore = false;

async function refreshQueue() {
  const left = screenGuard();
  const seq = ++queueSeq;
  const data = await fetchQueue(state.queueWanted);
  if (left() || seq !== queueSeq) return;
  state.queue = data;
  paintQueue();
}

async function showMore() {
  const left = screenGuard();
  const button = document.getElementById("show-more");
  const shownBefore = state.queue.cases.length;
  const seq = ++queueSeq;
  loadingMore = true;
  button.disabled = true;
  try {
    const page = await api(queuePath(QUEUE_PAGE_SIZE, state.queue.next_cursor), { timeout: POLL_TIMEOUT_MS });
    if (left() || seq !== queueSeq) return;
    const cases = [...state.queue.cases, ...page.cases];
    state.queue = { ...page, cases };
    state.queueWanted = Math.max(cases.length, QUEUE_PAGE_SIZE);
    paintQueue();
    // The button was disabled, so focus fell to the page: put it on the first new row.
    const row = app.querySelectorAll("[data-testid=queue-table] tbody tr")[shownBefore];
    if (row) row.querySelector("a").focus({ preventScroll: true });
    watchQueue();
  } catch (e) {
    if (left()) return;
    button.disabled = false;
    toast(e instanceof NetworkError ? "Could not load more cases. Try again." : e.message);
  } finally {
    loadingMore = false;
  }
}

// While briefs are building, ask about just those cases; reload the list when one changes,
// and every tenth time anyway so cases added elsewhere still appear.
function watchQueue() {
  const rows = () => [...state.queue.cases, ...state.queue.follow_up].filter(isPending);
  if (!rows().length) return;
  let ticks = 0;
  poll(async () => {
    if (loadingMore) return true;
    const left = screenGuard();
    const pending = [...new Map(rows().map((c) => [c.id, c])).values()];
    ticks += 1;
    if (pending.length <= 5 && ticks % 10) {
      const statuses = await Promise.all(pending.map((c) => caseStatus(c.id)));
      if (left()) return false;
      if (statuses.every((s, i) => s && s.status === pending[i].status)) return true;
    }
    await refreshQueue();
    return rows().length > 0;
  });
}

async function renderQueue() {
  const left = screenGuard();
  await ensureConfig();
  if (left()) return;
  setNav("queue");
  const seq = ++queueSeq;
  const data = await fetchQueue(state.queueWanted);
  if (left() || seq !== queueSeq) return;
  state.queue = data;
  paintQueue();
  watchQueue();
}

// ------------------------------------------------------------------ polling

let pollTimer = null;
let pollNow = null; // runs the waiting poll at once (used when the browser comes back online)
let updateTimer = null;
function stopUpdateWatch() {
  if (updateTimer) {
    clearInterval(updateTimer);
    updateTimer = null;
  }
}

function setConnectionLost(lost) {
  document.getElementById("conn-lost").hidden = !lost;
}

function stopPoll() {
  clearTimeout(pollTimer);
  pollNow = null;
  setConnectionLost(false);
}

// Calls `check` every 1.2 s until it resolves false or the user leaves the screen.
// A failure never ends the loop: the wait doubles up to 30 s and a notice is shown.
function poll(check) {
  const left = screenGuard();
  let failures = 0;
  const run = async () => {
    clearTimeout(pollTimer);
    pollNow = null;
    if (left()) return;
    let again = true;
    try {
      again = await check();
      if (left()) return;
      failures = 0;
      setConnectionLost(false);
    } catch (e) {
      if (left() || e.status === 401) return;
      failures += 1;
      setConnectionLost(true);
    }
    if (again) wait();
  };
  const wait = () => {
    clearTimeout(pollTimer);
    pollNow = run;
    pollTimer = setTimeout(run, failures ? Math.min(1000 * 2 ** failures, POLL_MAX_MS) : POLL_MS);
  };
  wait();
}

// Resolves null when the case no longer exists.
async function caseStatus(id) {
  try {
    return await api(`/api/cases/${id}/status`, { timeout: POLL_TIMEOUT_MS });
  } catch (e) {
    if (e.status === 404) return null;
    throw e;
  }
}

// ------------------------------------------------------------------ screens: new case

async function renderNew() {
  const left = screenGuard();
  const c = await ensureConfig();
  if (left()) return;
  setNav("new");
  const tabs = [["fhir", "From Epic (FHIR)"]];
  if (c.dev_inputs) tabs.push(["testset", "Synthetic test case"], ["paste", "Paste fake notes (development)"]);
  const active = c.dev_inputs ? "testset" : "fhir";
  const common = `
    <div class="field"><label for="nurse">UR nurse's message (verbatim)</label><textarea id="nurse" placeholder="Paste the request from the workqueue"></textarea></div>
    <div class="field"><label for="free">Denial reason, payer's quoted guideline, notes (optional)</label><textarea id="free"></textarea></div>`;
  const sandboxPicks = (c.sandbox_patients || []).length
    ? `<div class="sandbox-picks" data-testid="sandbox-picks">
        <div class="sandbox-picks-head">
          <span class="small muted">Epic sandbox fake patients (click to fill):</span>
          ${c.sandbox_patients_url
            ? `<a class="small" href="${esc(c.sandbox_patients_url)}" target="_blank" rel="noopener noreferrer" data-testid="sandbox-patients-link">Browse all Epic test patients (FHIR IDs &amp; MRNs) ↗</a>`
            : ""}
        </div>
        <div class="type-picker">${c.sandbox_patients
          .map((p) => {
            const tip = `${p.note}${p.mrn ? ` · MRN ${p.mrn}` : ""} · FHIR ID ${p.id}`;
            const mrnTag = p.mrn ? ` <span class="muted">(${esc(p.mrn)})</span>` : "";
            return `<button type="button" data-sandbox-pid="${esc(p.id)}" title="${esc(tip)}">${esc(p.name)}${mrnTag}</button>`;
          })
          .join("")}</div>
      </div>`
    : "";
  const fhirNotice = c.fhir_configured
    ? ""
    : `<div class="warn-banner" style="margin-bottom:12px" data-testid="fhir-unconfigured">
        <strong>Epic FHIR isn't connected yet.</strong> Paste your Non-Production Client ID in
        <a href="#/settings">Settings</a> first, then come back here to pull fake patients from Epic.
      </div>`;
  const fhirPayerField = c.dev_inputs
    ? `<div class="field"><label for="fhir-payer">Payer override (development / sandbox only)</label>
         <input type="text" id="fhir-payer" list="fhir-payer-list" placeholder="Leave blank for Epic coverage (e.g. Medicare)">
         <datalist id="fhir-payer-list">
           <option value="Medicare"></option>
           <option value="Tufts Medicare Preferred (Medicare Advantage)"></option>
           <option value="Harvard Pilgrim"></option>
         </datalist>
       </div>`
    : "";
  app.innerHTML = `<div class="pagehead"><h1>New case</h1>
      <span class="sub">The app gathers the chart and builds the brief in the background.</span></div>
    <section class="card">
      <div class="tabs" role="tablist">${tabs.map(([k, l]) => `<button type="button" data-tab="${k}" class="${k === active ? "on" : ""}">${esc(l)}</button>`).join("")}</div>
      <form id="new-form">
        <div data-pane="fhir" ${active === "fhir" ? "" : "hidden"}>
          ${fhirNotice}
          <div class="form-grid">
            <div class="field"><label for="pid">Patient (FHIR id or MRN)</label><input type="text" id="pid"></div>
            <div class="field"><label for="eid">Encounter id (optional)</label><input type="text" id="eid"></div>
            ${fhirPayerField}
          </div>
          ${sandboxPicks}
          <p class="small muted" style="margin-bottom:12px">Before IT approval this reads only Epic's test environment (fhir.epic.com) with fake patients.</p>
        </div>
        <div data-pane="testset" ${active === "testset" ? "" : "hidden"}>
          <div class="field"><label for="tid">Synthetic case</label><select id="tid">${c.testset.map((t) => `<option value="${esc(t.id)}">${esc(t.id)} — ${esc(t.title)}</option>`).join("")}</select></div>
          <p class="small muted" style="margin-bottom:12px">Leave the message blank to use the case's own UR request.</p>
        </div>
        <div data-pane="paste" hidden>
          <div class="form-grid">
            <div class="field"><label for="pname">Fake patient name</label><input type="text" id="pname" placeholder="Test, Patient"></div>
            <div class="field"><label for="pmrn">Fake MRN</label><input type="text" id="pmrn" placeholder="SYN-0000"></div>
            <div class="field"><label for="payer">Payer</label><input type="text" id="payer" placeholder="Harvard Pilgrim"></div>
            <div class="field"><label for="arr">Arrival</label><input type="datetime-local" id="arr"></div>
            <div class="field"><label for="ord">Admission order</label><input type="datetime-local" id="ord"></div>
            <div class="field"><label for="dc">Discharge (if discharged)</label><input type="datetime-local" id="dc"></div>
          </div>
          <div class="field"><label for="notes">Fake notes</label>
            <textarea id="notes" style="min-height:180px" placeholder="=== Progress note | Ana Lee, MD | 2025-01-07 09:00 ===&#10;note text…"></textarea></div>
        </div>
        ${common}
        <div class="row">
          <button class="btn primary" type="submit" id="new-submit">Create case and build brief</button>
          <span class="loading-inline" id="new-loading" data-testid="new-loading" hidden>
            <span class="spinner" aria-hidden="true"></span>
            <span id="new-loading-text">Loading…</span>
          </span>
        </div>
        <div class="status-box err" id="new-err" data-testid="new-err" role="alert" hidden></div>
      </form>
    </section>`;
  let mode = active;
  app.querySelectorAll("[data-tab]").forEach((b) =>
    b.addEventListener("click", () => {
      mode = b.dataset.tab;
      app.querySelectorAll("[data-tab]").forEach((x) => x.classList.toggle("on", x === b));
      app.querySelectorAll("[data-pane]").forEach((p) => {
        p.hidden = p.dataset.pane !== mode;
      });
    }),
  );
  app.querySelectorAll("[data-sandbox-pid]").forEach((b) =>
    b.addEventListener("click", () => {
      document.getElementById("pid").value = b.dataset.sandboxPid;
      app.querySelectorAll("[data-sandbox-pid]").forEach((x) => x.classList.toggle("on", x === b));
    }),
  );
  document.getElementById("new-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = (id) => document.getElementById(id).value;
    const body = { source: mode, nurse_message: v("nurse"), free_text: v("free") };
    if (mode === "fhir") {
      const fhirPayer = document.getElementById("fhir-payer");
      Object.assign(body, {
        patient_id: v("pid"),
        encounter_id: v("eid") || null,
        ...(fhirPayer && fhirPayer.value.trim() ? { payer: fhirPayer.value.trim() } : {}),
      });
    }
    if (mode === "testset") body.testset_id = v("tid");
    if (mode === "paste") {
      Object.assign(body, {
        notes: v("notes"), patient_name: v("pname"), mrn: v("pmrn"), payer: v("payer"),
        arrival: v("arr"), admit_order_time: v("ord"), discharge: v("dc"),
      });
    }
    const err = document.getElementById("new-err");
    const submitBtn = document.getElementById("new-submit");
    const loading = document.getElementById("new-loading");
    const loadingText = document.getElementById("new-loading-text");
    err.hidden = true;
    if (mode === "fhir" && !body.patient_id.trim()) {
      err.textContent = "Enter a Patient FHIR ID (or click one of the fake patients above) first.";
      err.hidden = false;
      return;
    }
    submitBtn.disabled = true;
    loadingText.textContent =
      mode === "fhir" ? "Pulling chart from Epic FHIR… this can take several seconds." : "Creating case…";
    loading.hidden = false;
    try {
      const res = await api("/api/cases", { method: "POST", body });
      if (left()) return;
      location.hash = `#/case/${res.id}`;
    } catch (ex) {
      const fallback =
        ex instanceof TypeError
          ? "Could not reach the Open P2P server. Make sure the app is still running and try again."
          : "Could not load the chart. Please check your settings and try again.";
      err.textContent = (ex && ex.message && !(ex instanceof TypeError)) ? ex.message : fallback;
      err.hidden = false;
    } finally {
      submitBtn.disabled = false;
      loading.hidden = true;
    }
  });
}

// ------------------------------------------------------------------ case loading

async function loadCase(id) {
  const c = await api(`/api/cases/${id}`);
  state.cache.set(id, c);
  return c;
}

function notReady(c) {
  if (c.status === "ready") return false;
  const msg =
    c.status === "error"
      ? `<p class="err">The brief could not be built: ${esc(c.error)}</p>
         <button class="btn" type="button" id="retry">Try again</button>`
      : `<div class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>Gathering facts, checking rules and building the brief…</span></div>`;
  app.innerHTML = `<div class="pagehead"><h1>${esc(c.patient_name)}</h1><span class="sub">${esc(c.mrn)}</span>
      ${statusPill(c.status)}</div><section class="card">${msg}</section>`;
  const retry = document.getElementById("retry");
  if (retry) {
    retry.addEventListener("click", async () => {
      await api(`/api/cases/${c.id}/rebuild`, { method: "POST" });
      route();
    });
  } else {
    poll(async () => {
      const left = screenGuard();
      const s = await caseStatus(c.id);
      if (left()) return false;
      if (s && s.status === c.status && s.status !== "ready") return true;
      route();
      return false;
    });
  }
  return true;
}

function caseNav(c, here) {
  const links = [
    ["review", `#/case/${c.id}`, "Secondary review"],
    ["call", `#/case/${c.id}/call`, "P2P call screen"],
    ["log", `#/case/${c.id}/log`, "Post-call log"],
  ];
  return links
    .map(([k, href, label]) => `<a class="btn${k === here ? " primary" : ""}" href="${href}">${esc(label)}</a>`)
    .join("");
}

// ------------------------------------------------------------------ screens: secondary review

async function renderReview(id) {
  const left = screenGuard();
  const cfg = await ensureConfig();
  if (left()) return;
  setNav("");
  const c = await loadCase(id);
  if (left() || notReady(c)) return;
  const b = c.brief;
  const s = b.secondary;
  const h = s.header;
  const typeButtons = cfg.request_types
    .map((t) => `<button type="button" data-type="${esc(t.value)}" class="${t.value === c.request_type ? "on" : ""}">${esc(t.label)}</button>`)
    .join("");
  const changed = c.changed && c.changed.sentences.length ? sectionCard(c.changed, { cls: "changed", id: "changed" }) : "";
  app.innerHTML = `
    <div class="pagehead"><h1>${esc(c.patient_name)}</h1><span class="sub">${esc(c.mrn)} · ${esc(b.payer)}</span>
      <div class="actions">${caseNav(c, "review")}</div></div>
    ${gatherWarningsHtml(b.gather_warnings)}
    ${extractionErrorsHtml(b.extraction_errors)}
    ${changed}
    <div class="casehead">
      <section class="card"><h3>UR nurse's message</h3>
        <div class="nurse-msg" data-testid="nurse-message">${esc(h.nurse_message || "(no message)")}</div>
        <div style="margin-top:10px"><span class="small"><strong>Request type:</strong></span>
          <span class="confirm-note${c.request_type_confirmed ? " ok" : ""}" id="type-note">${c.request_type_confirmed ? "confirmed" : "guessed from the message — click to confirm"}</span>
          <div class="type-picker" data-testid="type-picker">${typeButtons}</div></div>
      </section>
      <section class="card"><h3>Stay</h3><dl class="facts-dl">
        <dt>Payer</dt><dd>${esc(b.payer)} <span class="muted small">(${esc(b.payer_type.replace("_", " "))})</span></dd>
        <dt>Hospital day</dt><dd data-testid="hospital-day">${h.hospital_day}</dd>
        <dt>Midnights passed</dt><dd>${h.midnights}</dd>
        <dt>Status</dt><dd>${esc(h.status || "—")}${h.admit_order_time ? ` · order ${esc(h.admit_order_time)}` : ""}</dd>
        <dt>Arrival</dt><dd>${esc(h.arrival)}</dd>
        <dt>Discharge</dt><dd>${esc(h.discharge || "not discharged")}</dd>
      </dl></section>
    </div>
    <div class="stack" style="margin-top:14px">
      ${sectionCard(s.lead, { references: c.references, id: "lead" })}
      <section class="card"><h2 style="margin-bottom:8px">Day grid</h2>${gridHtml(b.grid, { learning: c.learning })}</section>
      ${scoresHtml(b.scores)}
      ${medicareMapHtml(b.medicare_map)}
      <div class="cols">
        ${sectionCard(s.supporting_inpatient)}
        ${sectionCard(s.supporting_lower)}
      </div>
      <div class="cols3">
        ${sectionCard(s.current_status)}
        ${sectionCard(s.diagnoses)}
        ${sectionCard(s.discharge)}
      </div>
      <div class="cols3">
        ${sectionCard(s.documentation_gaps)}
        ${sectionCard(s.questions_for_attending)}
        ${sectionCard(s.physician_queries, { cls: "queries" })}
      </div>
      <section class="card ai-panel" id="ai-review-panel" data-testid="ai-review-panel">
        <div class="ai-panel-head">
          <h2>AI Review &amp; Questions</h2>
          <span class="ai-pill">AI suggestions · Verify against chart</span>
        </div>
        <p class="small muted">Uses only this patient's available chart and reference documents on file — no internet searches, guessing, or fabricated details.</p>
        <div class="ai-presets" data-testid="ai-presets">
          ${(cfg.ai_presets || [])
            .filter((p) => !p.payer_types || !p.payer_types.length || p.payer_types.includes(b.payer_type))
            .map(
              (p) =>
                `<button type="button" class="btn ai-preset-btn${p.primary ? " primary" : ""}" data-ai-preset="${esc(p.id)}" title="${esc(p.description || "")}">${esc(p.label)}</button>`,
            )
            .join("")}
        </div>
        <div class="ai-custom-wrap">
          <label for="ai-custom-q">Ask a custom question about this patient</label>
          <div class="ai-custom-row">
            <input type="text" id="ai-custom-q" data-testid="ai-custom-q" placeholder="e.g. What IV medications or oxygen needs are documented after Day 2?">
            <button class="btn" type="button" id="ai-custom-btn" data-testid="ai-custom-btn">Ask AI</button>
          </div>
          <div class="help">Strictly limited to this selected patient's record. If the chart does not have enough information, the AI is instructed to say so.</div>
        </div>
        <div id="ai-review-out" data-testid="ai-review-out"></div>
      </section>
      <section class="card" id="decision-panel"><h2 style="margin-bottom:4px">Decision</h2>
        <p class="small muted" style="margin-bottom:10px">Mirrors the Epic secondary review form. You pick; the app never picks.</p>
        <div class="decisions">${cfg.decisions.map((d) => `<button type="button" data-decision="${esc(d)}" class="${d === c.decision ? "on" : ""}">${esc(d)}</button>`).join("")}</div>
        <div class="checks" style="margin-top:10px"><label><input type="checkbox" id="monitoring" ${c.monitoring ? "checked" : ""}> Mark Monitoring (returns to Follow-up tomorrow morning)</label></div>
        <div id="decision-out">${c.pa_comment ? commentHtml(c.pa_comment, null) : ""}</div>
      </section>
      <div class="row small muted"><span>Brief built ${esc(fmtTime(b.built_at))} by ${esc(b.extractor)} in ${b.build_seconds}s · ${b.facts.length} checked facts · ${b.rejections.length} rule rejections logged</span>
        <span class="spacer"></span>
        <button class="btn small" type="button" id="rebuild">Re-gather and rebuild</button>
        <button class="btn small danger" type="button" id="delete">Delete case</button></div>
    </div>`;
  wireFactLinks(app, id);
  app.querySelectorAll("[data-type]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await api(`/api/cases/${id}/request-type`, { method: "POST", body: { request_type: btn.dataset.type } });
      toast("Request type confirmed");
      route();
    }),
  );
  app.querySelectorAll("[data-decision]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      const res = await api(`/api/cases/${id}/decision`, {
        method: "POST",
        body: { decision: btn.dataset.decision, monitoring: document.getElementById("monitoring").checked },
      });
      if (left()) return;
      app.querySelectorAll("[data-decision]").forEach((x) => x.classList.toggle("on", x === btn));
      document.getElementById("decision-out").innerHTML = commentHtml(res.pa_comment, res.full_note);
      wireComment(res);
    }),
  );
  if (c.pa_comment) wireComment({ pa_comment: c.pa_comment, full_note: null });

  const aiOut = document.getElementById("ai-review-out");
  const aiCustomInput = document.getElementById("ai-custom-q");
  const aiCustomBtn = document.getElementById("ai-custom-btn");
  const aiPresetBtns = [...app.querySelectorAll("[data-ai-preset]")];
  const setAiBusy = (busy) => {
    aiPresetBtns.forEach((b) => {
      b.disabled = busy;
    });
    if (aiCustomBtn) aiCustomBtn.disabled = busy;
  };
  const runSecondaryAi = async ({ preset = null, question = "", label = "AI analysis" }) => {
    if (!preset && !question.trim()) {
      aiOut.innerHTML = `<div class="status-box err">Type a question about this patient first, or click one of the review buttons above.</div>`;
      return;
    }
    setAiBusy(true);
    aiOut.innerHTML = `<div class="status-box info"><span class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>Running <strong>${esc(label)}</strong> against this patient's chart and reference docs…</span></span></div>`;
    try {
      const res = await api(`/api/cases/${id}/ai-review`, {
        method: "POST",
        body: { preset, question },
      });
      renderAiResultBox(
        aiOut,
        res,
        b.payer,
        "AI suggestion (unchecked) — verify every detail against the checked chart above before entering a decision.",
        "ai-result",
        id,
      );
    } catch (ex) {
      const msg = (ex && ex.message) || "Could not reach the AI server.";
      aiOut.innerHTML = `<div class="status-box err">${esc(msg)} <a href="#/settings">Open Settings</a></div>`;
    } finally {
      setAiBusy(false);
    }
  };
  aiPresetBtns.forEach((btn) =>
    btn.addEventListener("click", () =>
      runSecondaryAi({
        preset: btn.dataset.aiPreset,
        question: aiCustomInput ? aiCustomInput.value.trim() : "",
        label: btn.textContent.trim(),
      }),
    ),
  );
  if (aiCustomBtn) {
    aiCustomBtn.addEventListener("click", () =>
      runSecondaryAi({ question: aiCustomInput.value, label: "Custom question" }),
    );
  }
  if (aiCustomInput) {
    aiCustomInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        runSecondaryAi({ question: aiCustomInput.value, label: "Custom question" });
      }
    });
  }

  document.getElementById("rebuild").addEventListener("click", async () => {
    await api(`/api/cases/${id}/rebuild`, { method: "POST" });
    route();
  });
  document.getElementById("delete").addEventListener("click", async () => {
    if (!window.confirm("Delete this case and its brief now? This cannot be undone.")) return;
    await api(`/api/cases/${id}`, { method: "DELETE" });
    toast("Case deleted");
    location.hash = "#/queue";
  });
}

function commentHtml(comment, note) {
  return `<div class="comment-box"><output id="pa-comment" data-testid="pa-comment">${esc(comment)}</output>
      <button class="btn primary" type="button" id="copy-comment">Copy</button></div>
    <div class="charcount">${comment.length} characters · sized for Epic's one-line comment box</div>
    ${note ? `<details style="margin-top:10px"><summary class="small" style="cursor:pointer">Full secondary review note</summary>
      <pre class="note" id="full-note">${esc(note)}</pre><button class="btn small" type="button" id="copy-note">Copy note</button></details>` : ""}`;
}

function wireComment(res) {
  const c = document.getElementById("copy-comment");
  if (c) c.addEventListener("click", () => copyText(res.pa_comment));
  const n = document.getElementById("copy-note");
  if (n) n.addEventListener("click", () => copyText(res.full_note));
}

// ------------------------------------------------------------------ screens: peer-to-peer call

function hitHtml(f) {
  const rating = { strong: "strong", depends: "moderate", weak: "weak" }[f.strength] || "discharge";
  return `<div class="hit" data-testid="search-hit">
    <div class="hit-head">${f.loc_label ? chip(rating) : ""}Day ${f.hospital_day} · ${esc(fmtTime(f.datetime))} · ${esc(f.source.label)}</div>
    <div class="hit-stmt">${factLink(f.statement, [f.fact_id])}</div>
    <div class="quote">${esc(f.quote)}</div></div>`;
}

async function renderCall(id) {
  const left = screenGuard();
  const cfg = await ensureConfig();
  if (left()) return;
  setNav("");
  const c = await loadCase(id);
  if (left() || notReady(c)) return;
  const b = c.brief;
  const p = b.p2p;
  const facts = new Map(b.facts.map((f) => [f.fact_id, f]));
  const dbd = p.day_before_discharge;
  const func = p.function_fact_ids.map((fid) => facts.get(fid)).filter(Boolean);
  const payerRefs = (c.payer_references || []).map((r) => `<li>${esc(r.title)}</li>`).join("");
  app.innerHTML = `
    <div class="pagehead"><h1>Peer-to-peer: ${esc(c.patient_name)}</h1><span class="sub">${esc(b.payer)}</span>
      <div class="actions">${caseNav(c, "call")}</div></div>
    ${gatherWarningsHtml(b.gather_warnings)}
    ${extractionErrorsHtml(b.extraction_errors)}
    <section class="opening" data-testid="opening">${p.opening.sentences.map((s) => `<p>${factLink(s.text, s.fact_ids)}</p>`).join("") || "<p class='none'>No opening statement could be built from checked facts.</p>"}</section>
    <div class="call-layout">
      <div class="stack">
        <section class="card"><h2 style="margin-bottom:8px">Day grid</h2>${gridHtml(b.grid, { compact: true, learning: c.learning })}</section>
        <section class="card" data-testid="dbd-panel"><h3>${esc(dbd.before_label || "Day before discharge")} vs ${esc(dbd.after_label || "discharge day")}</h3>
          <div class="compare">
            <div><h4>Day ${dbd.before_day ?? "—"}</h4>${sentenceList(dbd.before)}</div>
            <div><h4>Day ${dbd.after_day ?? "—"}</h4>${sentenceList(dbd.after)}</div>
          </div>
          <h4 style="margin-top:10px">What changed</h4>${sentenceList(dbd.changes.sentences)}
        </section>
      </div>
      <div class="stack">
        <section class="card"><label for="q">Search the checked facts (no AI) — press / to focus</label>
          <input type="search" id="q" class="searchbox" placeholder="day 3, oxygen, PT, discharge…" autocomplete="off" data-testid="search">
          <div class="search-meta" id="search-meta"></div>
          <div class="results" id="results" data-testid="results"></div></section>
        <section class="card" data-testid="payer-panel"><h3>Payer: ${esc(b.payer)}</h3>
          ${sentenceList(p.payer_panel.sentences)}${refsHtml(p.payer_panel.refs, c.references)}
          ${
            b.medicare_map && b.medicare_map.ma_points.length
              ? `<p class="small muted" style="margin-top:8px">Medicare Advantage call points:</p><ul class="section-list small" data-testid="ma-points">${b.medicare_map.ma_points
                  .map((m) => `<li>${esc(m.text)} <span class="muted">(${esc(m.basis)})</span></li>`)
                  .join("")}</ul>`
              : ""
          }
          ${payerRefs ? `<p class="small muted" style="margin-top:8px">Posted guidelines on file:</p><ul class="section-list small">${payerRefs}</ul>` : ""}
          <details style="margin-top:10px"><summary class="small" style="cursor:pointer">Reviewer quoted a guideline? Paste it to check the grid</summary>
            <textarea id="guideline" style="margin-top:8px" placeholder="Paste the guideline wording exactly as quoted"></textarea>
            <button class="btn small" type="button" id="check-guideline" style="margin-top:6px">Check grid against it</button>
            <div id="guideline-out" style="margin-top:8px"></div></details>
        </section>
        <section class="card" data-testid="function-panel"><h3>Function (PT/OT, verbatim)</h3>
          ${func.length ? func.map((f) => `<div class="func-item"><div class="quote">${factLink(f.quote, [f.fact_id])}</div>
            <div class="small muted">Day ${f.hospital_day} · ${esc(fmtTime(f.datetime))} · ${esc(f.source.author || f.source.label)}</div></div>`).join("") : `<p class="none">No PT/OT documentation.</p>`}
        </section>
        <section class="card ai-panel" id="p2p-ai-panel" data-testid="p2p-ai-panel">
          <div class="ai-panel-head">
            <h3>AI Call Assistant</h3>
            <span class="ai-pill">AI talking points · Verify against chart</span>
          </div>
          <p class="small muted">Uses only this patient's chart and reference docs on file — no internet searches, guessing, or fabricated details.</p>
          <div class="ai-presets" data-testid="p2p-ai-presets">
            ${(cfg.p2p_ai_presets || [])
              .map(
                (p) =>
                  `<button type="button" class="btn small ai-preset-btn${p.primary ? " primary" : ""}" data-p2p-preset="${esc(p.id)}" title="${esc(p.description || "")}">${esc(p.label)}</button>`,
              )
              .join("")}
          </div>
          <div class="ai-custom-wrap">
            <label for="ask-q">Custom question or reviewer argument</label>
            <div class="ai-custom-row">
              <input type="text" id="ask-q" placeholder="Ask about this patient, or paste a reviewer argument before clicking Rebut Denial…">
              <button class="btn" type="button" id="ask-btn">Ask AI</button>
            </div>
            <div class="help">Strictly limited to this patient's record. If the chart does not answer it, the AI is instructed to say so.</div>
          </div>
          <div id="ask-out" data-testid="p2p-ai-out"></div>
        </section>
      </div>
    </div>`;
  wireFactLinks(app, id);
  const q = document.getElementById("q");
  let timer = null;
  let seq = 0;
  const run = async () => {
    const term = q.value.trim();
    const mine = ++seq;
    if (!term) {
      document.getElementById("results").innerHTML = "";
      document.getElementById("search-meta").textContent = "";
      return;
    }
    const t0 = performance.now();
    const res = await api(`/api/cases/${id}/search?q=${encodeURIComponent(term)}`);
    if (mine !== seq || left()) return;
    const ms = Math.round(performance.now() - t0);
    document.getElementById("search-meta").textContent = `${res.hits.length} result(s) · ${ms} ms`;
    document.getElementById("results").innerHTML = res.hits.length
      ? res.hits.map((hit) => hitHtml(hit.fact)).join("")
      : `<p class="none">No checked fact matches “${esc(term)}”.</p>`;
  };
  q.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(run, 80);
  });
  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      clearTimeout(timer);
      run();
    }
  });
  document.getElementById("check-guideline").addEventListener("click", async () => {
    const res = await api(`/api/cases/${id}/guideline`, { method: "POST", body: { text: document.getElementById("guideline").value } });
    if (left()) return;
    document.getElementById("guideline-out").innerHTML = res.criteria
      .map((cr) => `<div class="crit"><div>${esc(cr.criterion)}</div>
        ${cr.days.length ? `<div class="days">${factLink(`Grid days: ${cr.days.join(", ")}`, cr.fact_ids)}</div>` : `<div class="nomatch">No grid fact addresses this.</div>`}</div>`)
      .join("") || `<p class="none">Nothing to check.</p>`;
  });
  const askOut = document.getElementById("ask-out");
  const askInput = document.getElementById("ask-q");
  const askBtn = document.getElementById("ask-btn");
  const p2pPresetBtns = [...app.querySelectorAll("[data-p2p-preset]")];
  const setP2pAiBusy = (busy) => {
    p2pPresetBtns.forEach((b) => {
      b.disabled = busy;
    });
    if (askBtn) askBtn.disabled = busy;
  };
  const runP2pAi = async ({ preset = null, question = "", label = "AI analysis" }) => {
    if (!preset && !question.trim()) {
      askOut.innerHTML = `<div class="status-box err">Type a question about this patient first, or click one of the P2P buttons above.</div>`;
      return;
    }
    setP2pAiBusy(true);
    askOut.innerHTML = `<div class="status-box info"><span class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>Running <strong>${esc(label)}</strong> against this patient's chart and reference docs…</span></span></div>`;
    try {
      const res = await api(`/api/cases/${id}/p2p-ai`, {
        method: "POST",
        body: { preset, question },
      });
      renderAiResultBox(
        askOut,
        res,
        b.payer,
        "Unchecked AI talking points — verify every number, day, and source with search before saying it on the call.",
        "p2p-ai-result",
        id,
      );
    } catch (ex) {
      const msg = (ex && ex.message) || "Could not reach the AI server.";
      askOut.innerHTML = `<div class="status-box err">${esc(msg)} <a href="#/settings">Open Settings</a></div>`;
    } finally {
      setP2pAiBusy(false);
    }
  };
  p2pPresetBtns.forEach((btn) =>
    btn.addEventListener("click", () => {
      let extra = askInput ? askInput.value.trim() : "";
      if (btn.dataset.p2pPreset === "p2p_rebut_denial") {
        const gEl = document.getElementById("guideline");
        const quoted = gEl ? gEl.value.trim() : "";
        if (quoted) {
          extra = extra ? `${extra}\n\nQuoted guideline:\n${quoted}` : `Quoted guideline:\n${quoted}`;
        }
      }
      runP2pAi({
        preset: btn.dataset.p2pPreset,
        question: extra,
        label: btn.textContent.trim(),
      });
    }),
  );
  if (askBtn) {
    askBtn.addEventListener("click", () =>
      runP2pAi({ question: askInput.value, label: "Custom question" }),
    );
  }
  if (askInput) {
    askInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        runP2pAi({ question: askInput.value, label: "Custom question" });
      }
    });
  }
}

document.addEventListener("keydown", (e) => {
  const q = document.getElementById("q");
  if (e.key === "/" && q && document.activeElement !== q && !["INPUT", "TEXTAREA"].includes(document.activeElement.tagName)) {
    e.preventDefault();
    q.focus();
  }
});

// ------------------------------------------------------------------ screens: post-call log

async function renderLog(id) {
  const left = screenGuard();
  const cfg = await ensureConfig();
  if (left()) return;
  setNav("");
  const c = await loadCase(id);
  if (left() || notReady(c)) return;
  const b = c.brief;
  const pc = await api(`/api/cases/${id}/postcall`);
  if (left()) return;
  const d = pc.defaults;
  const accepted = new Set();
  const acceptRows = b.grid.rows
    .flatMap((r) => r.inpatient.flatMap((it) => it.lines.map((l) => ({ day: r.day, label: it.label, line: l }))))
    .map((x) => `<div class="accept-row"><span class="day-tag">Day ${x.day}</span>
        <span class="txt">${factLink(x.line.text, x.line.fact_ids)} <span class="small muted">${esc(x.label)}</span></span>
        <button type="button" class="toggle" data-accept="${esc(x.line.fact_ids.join(","))}">Reviewer accepted this</button></div>`)
    .join("");
  const field = (key, label, value) =>
    `<div class="field"><label for="f-${key}">${esc(label)}</label><input type="text" id="f-${key}" value="${esc(value)}"></div>`;
  const prior = pc.logs.length
    ? `<section class="card"><h3>Earlier logs for this case</h3>${pc.logs.map((l) => `<p class="small"><strong>${esc(l.created_at)}</strong> · ${esc(l.outcome)} · day challenged ${esc(l.day_challenged ?? "—")}</p>`).join("")}</section>`
    : "";
  app.innerHTML = `
    <div class="pagehead"><h1>Post-call log: ${esc(c.patient_name)}</h1><span class="sub">About 30 seconds</span>
      <div class="actions">${caseNav(c, "log")}</div></div>
    <form id="log-form" class="stack">
      <section class="card"><h3>What the reviewer argued</h3>
        <div class="checks">${cfg.argument_picks.map((a, i) => `<label><input type="checkbox" name="arg" value="${esc(a)}" id="arg${i}"> ${esc(a)}</label>`).join("")}</div>
        <div class="field" style="margin-top:10px"><label for="args-text">In their words (optional)</label><textarea id="args-text"></textarea></div>
        <div class="form-grid">
          <div class="field"><label for="day-ch">Day challenged</label><select id="day-ch"><option value="">—</option>${b.grid.rows.map((r) => `<option value="${r.day}">Day ${r.day} (${esc(r.rating)})</option>`).join("")}</select></div>
          <div class="field"><label for="outcome">Outcome</label><select id="outcome" required><option value="">Choose…</option>${cfg.outcomes.map((o) => `<option>${esc(o)}</option>`).join("")}</select></div>
          ${field("final_determination", "Final determination (starts the 30-day deletion clock)", pc.final_determination || "")}
        </div>
      </section>
      <section class="card"><h3>Grid facts the reviewer accepted</h3>
        ${acceptRows || `<p class="none">No hospital-only care in the grid.</p>`}</section>
      <section class="card"><h3>Shared Excel row</h3>
        <div class="form-grid">
          ${field("service_department", "Service Department", d.service_department)}
          ${field("level_of_care_on_discharge", "Level of care on discharge", d.level_of_care_on_discharge || pc.preview["Level of care on discharge"])}
          ${field("secondary_payer", "Secondary Payer", d.secondary_payer || pc.preview["Secondary Payer"])}
          ${field("date_of_denial", "Date of Denial", d.date_of_denial)}
          ${field("denial_reason", "Denial Reason", d.denial_reason)}
          ${field("p2p_offered", "Peer to Peer offered", d.p2p_offered)}
          ${field("p2p_accepted", "Peer to Peer Accepted", d.p2p_accepted)}
          ${field("p2p_date", "Peer to Peer Date", d.p2p_date)}
          ${field("pa_name", "PA for Peer to Peer", d.pa_name)}
        </div>
        <div class="field"><label for="f-additional_notes">Additional Notes</label><textarea id="f-additional_notes"></textarea></div>
        <button class="btn primary" type="submit">Save log and build Excel row</button>
        <p class="err" id="log-err" hidden></p>
      </section>
      <section class="card" id="excel-out" hidden></section>
      ${prior}
    </form>`;
  wireFactLinks(app, id);
  app.querySelectorAll("[data-accept]").forEach((btn) =>
    btn.addEventListener("click", () => {
      const ids = btn.dataset.accept.split(",");
      const on = !btn.classList.contains("on");
      btn.classList.toggle("on", on);
      btn.textContent = on ? "✓ Accepted" : "Reviewer accepted this";
      ids.forEach((fid) => (on ? accepted.add(fid) : accepted.delete(fid)));
    }),
  );
  document.getElementById("log-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = (k) => document.getElementById(k).value;
    const body = {
      arguments: [...app.querySelectorAll("input[name=arg]:checked")].map((x) => x.value),
      arguments_text: v("args-text"),
      day_challenged: v("day-ch") ? Number(v("day-ch")) : null,
      outcome: v("outcome"),
      accepted_fact_ids: [...accepted],
    };
    ["service_department", "level_of_care_on_discharge", "secondary_payer", "date_of_denial", "denial_reason",
      "p2p_offered", "p2p_accepted", "p2p_date", "pa_name", "final_determination", "additional_notes"].forEach((k) => {
      body[k] = v(`f-${k}`);
    });
    const err = document.getElementById("log-err");
    err.hidden = true;
    try {
      const res = await api(`/api/cases/${id}/postcall`, { method: "POST", body });
      if (left()) return;
      const out = document.getElementById("excel-out");
      out.hidden = false;
      out.innerHTML = `<h3>Ready to paste into the shared Excel file</h3>
        <div class="excel-wrap"><table class="excel" data-testid="excel-row"><tr>${res.columns.map((k) => `<th>${esc(k)}</th>`).join("")}</tr>
          <tr>${res.columns.map((k) => `<td>${esc(res.values[k])}</td>`).join("")}</tr></table></div>
        <div class="row" style="margin-top:10px"><button class="btn primary" type="button" id="copy-row">Copy row</button>
          <span class="small muted">Saved. A de-identified record was added to the permanent log.</span></div>`;
      document.getElementById("copy-row").addEventListener("click", () => copyText(res.excel_row));
      out.scrollIntoView({ block: "start" });
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
    }
  });
}

// ------------------------------------------------------------------ screens: records

let recordsSeq = 0;
async function renderRecords(tab = "access") {
  const gone = screenGuard();
  const seq = ++recordsSeq;
  const left = () => gone() || seq !== recordsSeq;
  await ensureConfig();
  if (left()) return;
  setNav("records");
  const tabs = [["access", "Access record"], ["rejections", "Rule rejections"], ["learning", "Learning loop"]];
  let body = "";
  if (tab === "access") {
    const d = await api("/api/access-log");
    body = `<table class="table" data-testid="access-table"><thead><tr><th>When</th><th>Who</th><th>Case</th><th>Action</th></tr></thead><tbody>
      ${d.entries.map((e) => `<tr><td>${esc(e.ts)}</td><td>${esc(e.username)}</td><td class="mono">${esc(e.case_id || "")}</td><td>${esc(e.action)}</td></tr>`).join("")}</tbody></table>`;
  } else if (tab === "rejections") {
    const d = await api("/api/rejections");
    body = `<p class="small muted" style="margin-bottom:8px">Every fact or sentence the rule engine rejected, kept for the evaluation set.</p>
      <table class="table"><thead><tr><th>Rule</th><th>Code</th><th>Stage</th><th>Item</th><th>Extractor</th></tr></thead><tbody>
      ${d.entries.map((e) => `<tr><td>${e.rule}</td><td class="mono">${esc(e.code)}</td><td>${esc(e.stage)}</td><td>${esc(e.item)}</td><td class="small">${esc(e.extractor)}</td></tr>`).join("")}</tbody></table>`;
  } else {
    const d = await api("/api/learning");
    body = d.items.length
      ? `<p class="small muted" style="margin-bottom:8px">From ${d.records} de-identified post-call record(s). Edit strengths in config/hospital_only_care.yaml.</p>
        <table class="table"><thead><tr><th>Hospital-only care item</th><th>Accepted</th><th>By payer</th></tr></thead><tbody>
        ${d.items.map((i) => `<tr><td>${esc(i.label)}</td><td>${i.accepted}/${i.presented}</td>
          <td class="small">${Object.entries(i.by_payer).map(([p, v]) => `${esc(p)} ${v[0]}/${v[1]}`).join("; ")}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty">No post-call logs yet.</div>`;
  }
  if (left()) return;
  app.innerHTML = `<div class="pagehead"><h1>Records</h1></div><section class="card">
    <div class="tabs">${tabs.map(([k, l]) => `<button type="button" class="${k === tab ? "on" : ""}" data-rtab="${k}">${esc(l)}</button>`).join("")}</div>
    ${body}</section>`;
  app.querySelectorAll("[data-rtab]").forEach((b) => b.addEventListener("click", () => renderRecords(b.dataset.rtab)));
}

// ------------------------------------------------------------------ screens: settings

function normalizeEngineUrl(url) {
  return String(url || "")
    .trim()
    .replace(/\/+$/, "")
    .replace(/\/(chat\/completions|models)$/, "");
}

function resolveEngineMode(saved, presets) {
  if (saved.extractor !== "llm") return "heuristic";
  if (presets.some((p) => p.id === saved.provider && p.uses_endpoint)) return saved.provider;
  const url = normalizeEngineUrl(saved.base_url);
  const match = presets.find((p) => p.local && normalizeEngineUrl(p.base_url) === url);
  return match ? match.id : "custom";
}

function catalogFromPreset(preset) {
  if (preset.details && preset.details.length) return preset.details;
  return (preset.models || []).map((id) => ({ id, embedding: /embed/i.test(id) }));
}

async function renderSettings() {
  const left = screenGuard();
  await ensureConfig();
  if (left()) return;
  setNav("settings");
  const [s, fhir, updates, presetPayload] = await Promise.all([
    api("/api/settings/model"),
    api("/api/settings/fhir"),
    api("/api/settings/updates"),
    api("/api/settings/model/presets").catch(() => null),
  ]);
  if (left()) return;
  const presets =
    presetPayload && presetPayload.presets && presetPayload.presets.length
      ? presetPayload.presets
      : (s.providers || []).map((p) => ({
          ...p,
          local: Boolean(p.probe),
          status: p.uses_endpoint ? "custom" : "ready",
          models: [],
          details: [],
        }));
  let selectedMode = resolveEngineMode(s, presets);
  let hasSavedKey = Boolean(s.has_api_key);
  let forceText = false;
  let modelCatalog = [];
  let thinkingMode = s.thinking === "on" || s.thinking === "off" ? s.thinking : "auto";
  const initialPreset = presets.find((p) => p.id === selectedMode);
  if (initialPreset && initialPreset.local && initialPreset.status === "online") {
    modelCatalog = catalogFromPreset(initialPreset);
  }

  const privacyText = s.local_only_enforced
    ? "Real-patient mode: only AI servers on the local hospital network are allowed. External addresses are blocked."
    : "Synthetic mode (fake patients only): any custom endpoint is allowed for testing, including a local server or remote DGX Spark over an SSH tunnel.";

  const statusPill = (p) => {
    if (!p.local) return "";
    const online = p.status === "online";
    return `<span class="engine-status ${online ? "online" : "offline"}" data-testid="engine-status-${esc(p.id)}" title="${esc(p.error || "")}">${online ? "Online" : "Offline"}</span>`;
  };

  const providerCards = presets
    .map(
      (p) => `<label class="provider-card${p.id === selectedMode ? " on" : ""}" data-provider-card="${esc(p.id)}">
        <input type="radio" name="m-mode" value="${esc(p.id)}" ${p.id === selectedMode ? "checked" : ""}>
        <div class="provider-card-main">
          <div class="provider-title-row">
            <div class="provider-title">${esc(p.label)}</div>
            ${statusPill(p)}
          </div>
          <div class="provider-desc">${esc(p.description)}</div>
        </div>
      </label>`,
    )
    .join("");

  const currentTheme = getTheme();
  const themeCards = THEMES.map(
    (t) => `<button type="button" class="theme-card${t.id === currentTheme ? " on" : ""}" data-theme-choice="${esc(t.id)}" aria-pressed="${t.id === currentTheme ? "true" : "false"}">
      <div class="theme-swatch ${esc(t.id)}" aria-hidden="true">
        <span class="sw-bar"></span><span class="sw-card"></span><span class="sw-ink"></span>
      </div>
      <div>
        <div class="provider-title">${esc(t.label)}</div>
        <div class="provider-desc">${esc(t.desc)}</div>
      </div>
    </button>`,
  ).join("");

  app.innerHTML = `
    <div class="pagehead">
      <h1>Settings</h1>
      <span class="sub">Choose appearance, where the AI model runs, and whether this server looks for updates.</span>
    </div>
    <div class="settings-wrap">
      <section class="card" id="update-card" data-testid="update-settings">
        <div class="row" style="margin-bottom:6px">
          <h2>Updates</h2>
          <span class="pill" id="update-pill">Not checked yet</span>
        </div>
        <p class="small muted" style="margin-bottom:12px">
          Open P2P can look for a newer published copy of itself. The daily look never installs anything.
          An admin has to press Update now, which downloads the new copy, installs it, and restarts this server.
        </p>
        <dl class="update-facts">
          <div><dt>This copy</dt><dd id="update-current">…</dd></div>
          <div><dt>Latest published</dt><dd id="update-latest">Not checked yet</dd></div>
        </dl>
        <p class="help" id="update-message"></p>
        <form id="update-form">
          <div class="checks" style="margin:12px 0">
            <label><input type="checkbox" id="update-auto"> Check for updates once a day</label>
          </div>
          <div class="field">
            <label for="update-repo">GitHub repository</label>
            <input type="text" id="update-repo" autocomplete="off" spellcheck="false" maxlength="140">
            <div class="help">Public repository, written as owner/name. The usual value is SaltShaker87/Open-P2P. No token is sent.</div>
          </div>
          <div class="row">
            <button class="btn" type="submit" id="update-save">Save update settings</button>
            <button class="btn" type="button" id="update-check">Check now</button>
            <button class="btn primary" type="button" id="update-apply">Update now</button>
          </div>
        </form>
        <p class="small muted" id="update-admin-note" hidden style="margin-top:10px">
          Only an admin can check or install updates. In practice mode the dev account is an admin.
        </p>
        <div class="status-box" id="update-status" data-testid="update-status" hidden></div>
        <pre class="update-log" id="update-log" data-testid="update-log" hidden></pre>
      </section>

      <section class="card" data-testid="appearance-settings">
        <h2 style="margin-bottom:4px">Appearance</h2>
        <p class="small muted" style="margin-bottom:12px">
          Pick a color scheme for this browser. You can also switch anytime from the top bar.
        </p>
        <div class="theme-options">${themeCards}</div>
      </section>

      <form class="card" id="model-form" data-testid="model-settings">
        <h2 style="margin-bottom:4px">AI Model Connection</h2>
        <p class="small muted" style="margin-bottom:12px">
          Pick the engine that reads the chart. A green Online mark means that engine is running on this computer and its models can be chosen below.
        </p>
        <div class="provider-options" data-testid="provider-options">${providerCards}</div>

        <div id="endpoint-fields" ${selectedMode === "heuristic" ? "hidden" : ""}>
          <div class="field">
            <label for="m-url">Endpoint URL</label>
            <input type="text" inputmode="url" id="m-url" value="${esc(s.base_url || "")}" placeholder="http://127.0.0.1:8000/v1" autocomplete="off">
            <div class="help" id="url-help">Choosing a local engine fills this in. For a custom address, include the server URL. If you leave off <span class="mono">/v1</span>, it is added automatically.</div>
          </div>

          <div class="field" id="model-field">
            <label id="model-label" for="m-model">Model name</label>
            <div class="inline-field" id="model-picker-row" hidden>
              <select id="m-model-pick" data-testid="model-picker"></select>
            </div>
            <div class="inline-field" id="model-text-row">
              <input type="text" id="m-model" value="${esc(s.model || "")}" placeholder="e.g. nvidia/Nemotron-3.5-Bolt-74B-A9B" autocomplete="off">
              <button class="btn" type="button" id="load-models">Load models</button>
            </div>
            <button type="button" class="link model-type-link" id="show-model-text" hidden>Type a model name instead</button>
            <div class="help" id="model-help"></div>
          </div>

          <div class="field" id="thinking-field">
            <div class="checks">
              <label>
                <input type="checkbox" id="m-thinking" data-testid="model-thinking" ${thinkingMode === "on" ? "checked" : ""}>
                Model thinking (reasoning)
              </label>
            </div>
            <div class="help">Off by default for Ollama so answers stay fast and hidden reasoning does not use up the reply. Turn this on only if you want a thinking model to reason before it writes the answer.</div>
          </div>

          <details class="settings-adv">
            <summary>Advanced (API key, timeout, temperature)</summary>
            <div class="field" style="margin-top:10px">
              <label for="m-key">API key (optional)</label>
              <input type="password" id="m-key" value="" placeholder="${hasSavedKey ? "Saved on server — leave blank to keep" : "Leave blank if your local server does not require a key"}" autocomplete="new-password">
              <div class="checks" id="clear-key-wrap" style="margin-top:6px" ${hasSavedKey ? "" : "hidden"}>
                <label><input type="checkbox" id="m-clear-key"> Remove saved API key</label>
              </div>
            </div>
            <div class="settings-adv-grid">
              <div class="field">
                <label for="m-timeout">Timeout (seconds)</label>
                <input type="number" id="m-timeout" min="5" max="3600" step="1" value="${esc(s.timeout_seconds)}">
                <div class="help">How long to wait for a slow local model to read one note.</div>
              </div>
              <div class="field">
                <label for="m-temp">Temperature</label>
                <input type="number" id="m-temp" min="0" max="2" step="0.1" value="${esc(s.temperature)}">
                <div class="help">Keep at 0 for consistent, factual extraction.</div>
              </div>
            </div>
          </details>
        </div>

        <div class="privacy-note">${esc(privacyText)}</div>

        <div class="row">
          <button class="btn primary" type="submit" id="save-model">Save settings</button>
          <button class="btn" type="button" id="test-model" ${selectedMode === "heuristic" ? "hidden" : ""}>Test connection</button>
        </div>
        <div class="status-box" id="model-status" data-testid="model-status" hidden></div>
      </form>

      <form class="card" id="fhir-form" data-testid="fhir-settings">
        <div class="row" style="margin-bottom:6px">
          <h2>Epic FHIR Sandbox Connection</h2>
          <span class="pill ${fhir.configured ? "ready" : ""}" id="fhir-pill">${fhir.configured ? "Ready" : "Not configured"}</span>
        </div>
        <p class="small muted" style="margin-bottom:12px">
          Connects to Epic's public test playground (<span class="mono">fhir.epic.com</span>) so you can pull Epic's fake sandbox patients.
          When Epic MCP arrives in Q1 2027, this swaps in cleanly behind the same pipeline.
        </p>

        <div class="field">
          <label for="f-client-id">Non-Production Client ID</label>
          <input type="text" id="f-client-id" value="${esc(fhir.client_id || "")}" placeholder="Paste the Non-Production Client ID from fhir.epic.com → Build Apps" autocomplete="off">
          <div class="help">Found on your app's summary page on <span class="mono">fhir.epic.com</span> after clicking Save &amp; Ready for Sandbox.</div>
        </div>

        <div class="field">
          <label for="f-key-path">Private key file (stays on your computer)</label>
          <input type="text" id="f-key-path" value="${esc(fhir.private_key_path || "")}" placeholder="data/epic_sandbox/privatekey.pem" autocomplete="off">
          <div class="help" id="fhir-key-note">${
            fhir.key_exists
              ? "Private key file found on this computer. Never upload or share this file."
              : "Key file not found at this path yet."
          }</div>
        </div>

        ${
          fhir.cert_exists
            ? `<details class="settings-adv" style="margin-bottom:12px">
                <summary>Public certificate to upload to fhir.epic.com (safe to share with Epic)</summary>
                <p class="help" style="margin-top:6px">Upload <span class="mono">${esc(fhir.cert_path)}</span> as your Sandbox Public Key on Epic, or copy the text below if Epic asks you to paste it:</p>
                <pre class="cert-box" id="fhir-cert-pem">${esc(fhir.cert_pem)}</pre>
                <button class="btn small" type="button" id="copy-cert" style="margin-top:8px">Copy public certificate</button>
              </details>`
            : ""
        }

        <details class="settings-adv">
          <summary>Advanced Epic URLs</summary>
          <div class="field" style="margin-top:10px">
            <label for="f-base-url">FHIR R4 Base URL</label>
            <input type="text" id="f-base-url" value="${esc(fhir.base_url || "")}" autocomplete="off">
          </div>
          <div class="field">
            <label for="f-token-url">OAuth 2.0 Token URL</label>
            <input type="text" id="f-token-url" value="${esc(fhir.token_url || "")}" autocomplete="off">
          </div>
        </details>

        <div class="privacy-note">${
          fhir.sandbox_only
            ? "Synthetic mode: locked to Epic's public test environment (fhir.epic.com) with fake patients only."
            : "Real-patient mode: connects to your hospital's approved Epic FHIR endpoint."
        }</div>

        <div class="row">
          <button class="btn primary" type="submit" id="save-fhir">Save Epic settings</button>
          <button class="btn" type="button" id="test-fhir">Test Epic connection</button>
        </div>
        <div class="status-box" id="fhir-status" data-testid="fhir-status" hidden></div>
      </form>
    </div>`;

  app.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.dataset.themeChoice));
  });
  wireUpdates(updates);

  const statusBox = document.getElementById("model-status");
  const showStatus = (kind, msg, busy = false) => {
    statusBox.className = `status-box ${kind}`;
    statusBox.innerHTML = busy
      ? `<span class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>${esc(msg)}</span></span>`
      : esc(msg);
    statusBox.hidden = false;
  };

  const modelOptionLabel = (item) => {
    const bits = [];
    if (item.parameter_size) bits.push(item.parameter_size);
    if (item.size_label) bits.push(item.size_label);
    if (item.quantization) bits.push(item.quantization);
    if (item.embedding) bits.push("embedding");
    return bits.length ? `${item.id} · ${bits.join(" · ")}` : item.id;
  };

  const asCatalog = (res) => {
    if (res.details && res.details.length) return res.details;
    return (res.models || []).map((id) => ({ id, embedding: /embed/i.test(String(id)) }));
  };

  const paintPill = (preset) => {
    const pill = document.querySelector(`[data-testid="engine-status-${preset.id}"]`);
    if (!pill) return;
    const online = preset.status === "online";
    pill.textContent = online ? "Online" : "Offline";
    pill.classList.toggle("online", online);
    pill.classList.toggle("offline", !online);
    pill.title = preset.error || "";
  };

  const populateSelect = () => {
    const sel = document.getElementById("m-model-pick");
    const cur = document.getElementById("m-model").value.trim();
    const chat = modelCatalog.filter((item) => !item.embedding);
    const embed = modelCatalog.filter((item) => item.embedding);
    const option = (item) =>
      `<option value="${esc(item.id)}" ${item.id === cur ? "selected" : ""}>${esc(modelOptionLabel(item))}</option>`;
    let html = `<option value="">Choose a model…</option>`;
    if (chat.length && embed.length) {
      html += `<optgroup label="Chat models">${chat.map(option).join("")}</optgroup>`;
      html += `<optgroup label="Embedding models (not for reading notes)">${embed.map(option).join("")}</optgroup>`;
    } else {
      html += modelCatalog.map(option).join("");
    }
    sel.innerHTML = html;
    if (cur && modelCatalog.some((item) => item.id === cur)) sel.value = cur;
  };

  const currentPreset = () => presets.find((p) => p.id === selectedMode) || null;

  const syncModeUI = () => {
    const preset = currentPreset();
    const uses = preset ? Boolean(preset.uses_endpoint) : selectedMode !== "heuristic";
    document.getElementById("endpoint-fields").hidden = !uses;
    document.getElementById("test-model").hidden = !uses;
    app.querySelectorAll("[data-provider-card]").forEach((card) => {
      card.classList.toggle("on", card.dataset.providerCard === selectedMode);
    });
    const custom = selectedMode === "custom";
    const online = Boolean(preset && preset.local && preset.status === "online" && modelCatalog.length);
    const cur = document.getElementById("m-model").value.trim();
    const curKnown = !cur || modelCatalog.some((item) => item.id === cur);
    const showDropdown = modelCatalog.length > 0 && (online || custom);
    const showText = uses && (!showDropdown || custom || forceText || !curKnown);
    const pickerRow = document.getElementById("model-picker-row");
    const textRow = document.getElementById("model-text-row");
    pickerRow.hidden = !showDropdown;
    textRow.hidden = !showText;
    const loadBtn = document.getElementById("load-models");
    loadBtn.hidden = !uses;
    loadBtn.textContent = custom ? "Load models" : "Refresh";
    (showDropdown && !showText ? pickerRow : textRow).appendChild(loadBtn);
    document.getElementById("show-model-text").hidden = !(showDropdown && !showText);
    const label = document.getElementById("model-label");
    const dropdownOnly = showDropdown && !showText;
    label.textContent = dropdownOnly ? "Model" : "Model name";
    label.htmlFor = dropdownOnly ? "m-model-pick" : "m-model";
    const help = document.getElementById("model-help");
    if (!uses) {
      help.textContent = "";
    } else if (preset && preset.local && preset.status !== "online") {
      help.textContent =
        "This engine is offline. The address is filled in. Type a model name, or start the engine and press Refresh.";
    } else if (showDropdown) {
      const embedCount = modelCatalog.filter((item) => item.embedding).length;
      const chatCount = modelCatalog.length - embedCount;
      const chatLabel = `${chatCount} chat model${chatCount === 1 ? "" : "s"} ready.`;
      const embedLabel = `${embedCount} embedding model${embedCount === 1 ? "" : "s"} listed last (not for reading notes).`;
      help.textContent = embedCount ? `${chatLabel} ${embedLabel}` : `${chatCount} model${chatCount === 1 ? "" : "s"} ready on this engine.`;
    } else if (custom) {
      help.textContent = "Paste the server address, then load its models or type a model name.";
    } else {
      help.textContent = "Type the model name if the list is empty.";
    }
  };

  document.getElementById("m-model-pick").addEventListener("change", (e) => {
    if (e.target.value) document.getElementById("m-model").value = e.target.value;
  });

  document.getElementById("m-thinking").addEventListener("change", (e) => {
    thinkingMode = e.target.checked ? "on" : "off";
  });

  document.getElementById("show-model-text").addEventListener("click", () => {
    forceText = true;
    syncModeUI();
    document.getElementById("m-model").focus();
  });

  app.querySelectorAll("input[name=m-mode]").forEach((radio) => {
    radio.addEventListener("change", () => {
      selectedMode = radio.value;
      forceText = false;
      statusBox.hidden = true;
      const preset = presets.find((p) => p.id === selectedMode);
      if (preset && preset.base_url) document.getElementById("m-url").value = preset.base_url;
      if (preset && preset.local && preset.status === "online") {
        modelCatalog = catalogFromPreset(preset);
        const input = document.getElementById("m-model");
        const known = modelCatalog.some((item) => item.id === input.value.trim());
        if (modelCatalog.length && !known) {
          const chat = modelCatalog.find((item) => !item.embedding) || modelCatalog[0];
          input.value = chat.id;
        }
      } else {
        modelCatalog = [];
      }
      populateSelect();
      syncModeUI();
    });
  });

  const probePayload = () => {
    const keyInput = document.getElementById("m-key").value;
    const clearKey = document.getElementById("m-clear-key").checked;
    return {
      base_url: document.getElementById("m-url").value.trim(),
      model: document.getElementById("m-model").value.trim(),
      api_key: keyInput || null,
      clear_api_key: clearKey,
      thinking: thinkingMode,
    };
  };

  const loadBtn = document.getElementById("load-models");
  loadBtn.addEventListener("click", async () => {
    loadBtn.disabled = true;
    showStatus("info", "Checking endpoint for available models…", true);
    try {
      const res = await api("/api/settings/model/models", { method: "POST", body: probePayload() });
      if (res.base_url) document.getElementById("m-url").value = res.base_url;
      const preset = currentPreset();
      if (res.ok && res.models.length) {
        modelCatalog = asCatalog(res);
        if (!document.getElementById("m-model").value.trim() && modelCatalog.length === 1) {
          document.getElementById("m-model").value = modelCatalog[0].id;
        }
        forceText = false;
        if (preset && preset.local) {
          preset.status = "online";
          preset.details = modelCatalog;
          preset.models = modelCatalog.map((item) => item.id);
          preset.error = "";
          paintPill(preset);
        }
        populateSelect();
        syncModeUI();
        showStatus("ok", `Found ${res.models.length} model(s) on ${res.base_url}. Pick one above or keep your selection.`);
      } else if (res.ok) {
        modelCatalog = [];
        populateSelect();
        syncModeUI();
        showStatus("info", `Reached ${res.base_url}, but it returned an empty model list. Type the model name manually.`);
      } else {
        if (preset && preset.local) {
          preset.status = "offline";
          preset.error = res.error || "";
          paintPill(preset);
          syncModeUI();
        }
        showStatus("err", res.error || "Could not load models from this endpoint.");
      }
    } catch (ex) {
      showStatus("err", (ex && ex.message) || "Could not load models from this endpoint.");
    } finally {
      loadBtn.disabled = false;
    }
  });

  const testModelBtn = document.getElementById("test-model");
  testModelBtn.addEventListener("click", async () => {
    testModelBtn.disabled = true;
    showStatus("info", "Sending a quick test message to the AI server…", true);
    try {
      const res = await api("/api/settings/model/test", { method: "POST", body: probePayload() });
      if (res.base_url) document.getElementById("m-url").value = res.base_url;
      if (res.models && res.models.length) {
        modelCatalog = asCatalog(res);
        populateSelect();
      }
      if (res.model && !document.getElementById("m-model").value.trim()) {
        document.getElementById("m-model").value = res.model;
      }
      syncModeUI();
      showStatus(res.ok ? "ok" : "err", res.message || (res.ok ? "Connected." : "Connection failed."));
    } catch (ex) {
      showStatus("err", (ex && ex.message) || "Connection test failed. Please try again.");
    } finally {
      testModelBtn.disabled = false;
    }
  });

  document.getElementById("model-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const isCustom = selectedMode !== "heuristic";
    const keyInput = document.getElementById("m-key").value;
    const clearKey = document.getElementById("m-clear-key").checked;
    const body = {
      extractor: isCustom ? "llm" : "heuristic",
      provider: isCustom ? selectedMode : "custom",
      base_url: document.getElementById("m-url").value.trim(),
      model: document.getElementById("m-model").value.trim(),
      api_key: keyInput || null,
      clear_api_key: clearKey,
      timeout_seconds: Number(document.getElementById("m-timeout").value) || 600,
      temperature: Number(document.getElementById("m-temp").value) || 0,
      thinking: thinkingMode,
    };
    try {
      const saved = await api("/api/settings/model", { method: "PUT", body });
      if (saved.base_url) document.getElementById("m-url").value = saved.base_url;
      hasSavedKey = Boolean(saved.has_api_key);
      document.getElementById("m-key").value = "";
      document.getElementById("m-key").placeholder = hasSavedKey
        ? "Saved on server — leave blank to keep"
        : "Leave blank if your local server does not require a key";
      document.getElementById("m-clear-key").checked = false;
      document.getElementById("clear-key-wrap").hidden = !hasSavedKey;
      thinkingMode = saved.thinking === "on" || saved.thinking === "off" ? saved.thinking : "auto";
      document.getElementById("m-thinking").checked = thinkingMode === "on";
      await ensureConfig(true);
      const summary =
        saved.extractor === "llm"
          ? `Saved. New cases and Rebuild will now use ${saved.model_label} at ${saved.base_url}.`
          : "Saved. The app is now using the Offline baseline (no AI).";
      showStatus("ok", summary);
      toast("Settings saved");
    } catch (ex) {
      showStatus("err", ex.message);
    }
  });

  populateSelect();
  syncModeUI();

  const fhirStatus = document.getElementById("fhir-status");
  const showFhirStatus = (kind, msg, busy = false) => {
    fhirStatus.className = `status-box ${kind}`;
    fhirStatus.innerHTML = busy
      ? `<span class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>${esc(msg)}</span></span>`
      : esc(msg);
    fhirStatus.hidden = false;
  };
  const fhirPayload = () => ({
    client_id: document.getElementById("f-client-id").value.trim(),
    private_key_path: document.getElementById("f-key-path").value.trim(),
    base_url: document.getElementById("f-base-url").value.trim(),
    token_url: document.getElementById("f-token-url").value.trim(),
  });
  const copyCert = document.getElementById("copy-cert");
  if (copyCert) copyCert.addEventListener("click", () => copyText(fhir.cert_pem));

  const testFhirBtn = document.getElementById("test-fhir");
  testFhirBtn.addEventListener("click", async () => {
    testFhirBtn.disabled = true;
    showFhirStatus("info", "Signing in to Epic FHIR and checking a fake sandbox patient…", true);
    try {
      const res = await api("/api/settings/fhir/test", { method: "POST", body: fhirPayload() });
      showFhirStatus(res.ok ? "ok" : "err", res.message || (res.ok ? "Connected." : "Connection failed."));
    } catch (ex) {
      showFhirStatus("err", (ex && ex.message) || "Epic connection test failed. Please try again.");
    } finally {
      testFhirBtn.disabled = false;
    }
  });

  document.getElementById("fhir-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const saved = await api("/api/settings/fhir", { method: "PUT", body: fhirPayload() });
      const pill = document.getElementById("fhir-pill");
      pill.textContent = saved.configured ? "Ready" : "Not configured";
      pill.className = `pill ${saved.configured ? "ready" : ""}`;
      document.getElementById("fhir-key-note").textContent = saved.key_exists
        ? "Private key file found on this computer. Never upload or share this file."
        : "Key file not found at this path yet.";
      await ensureConfig(true);
      showFhirStatus(
        "ok",
        saved.configured
          ? "Epic FHIR settings saved. You can test the connection here or pull a fake patient under New case → From Epic (FHIR)."
          : "Saved. Add your Non-Production Client ID once you register your app on fhir.epic.com.",
      );
      toast("Epic settings saved");
    } catch (ex) {
      showFhirStatus("err", ex.message);
    }
  });
}

// ------------------------------------------------------------------ router

function paintUpdate(view) {
  const pill = document.getElementById("update-pill");
  const current = document.getElementById("update-current");
  const latest = document.getElementById("update-latest");
  const message = document.getElementById("update-message");
  const log = document.getElementById("update-log");
  if (!pill || !view) return;
  const working = view.state === "checking" || view.state === "updating" || view.state === "restarting";
  if (!view.checked_at) {
    pill.textContent = "Not checked yet";
    pill.className = "pill";
  } else if (working) {
    pill.textContent = view.state === "restarting" ? "Restarting" : "Working";
    pill.className = "pill building";
  } else if (view.state === "failed" || view.state === "refused") {
    pill.textContent = "Needs attention";
    pill.className = "pill error";
  } else if (view.update_available) {
    pill.textContent = "Update available";
    pill.className = "pill building";
  } else {
    pill.textContent = "Up to date";
    pill.className = "pill ready";
  }
  current.textContent = (view.current && view.current.summary) || "Unknown";
  latest.textContent = (view.latest && view.latest.summary) || (view.checked_at ? "Nothing newer to show" : "Not checked yet");
  message.textContent = view.message || "";
  const lines = (view.log || []).map((line) => `${line.ts ? `${line.ts} ` : ""}${line.message}`);
  log.hidden = lines.length === 0;
  log.textContent = lines.join("\n");
  const admin = Boolean(view.admin);
  document.getElementById("update-auto").disabled = !admin || working;
  document.getElementById("update-repo").disabled = !admin || working;
  document.getElementById("update-save").disabled = !admin || working;
  document.getElementById("update-check").disabled = !admin || working;
  const canApply = admin && view.update_available && !working;
  document.getElementById("update-apply").disabled = !canApply;
  document.getElementById("update-admin-note").hidden = admin;
  const badge = document.getElementById("update-badge");
  if (badge) badge.hidden = !view.update_available;
}

function showUpdateStatus(kind, msg, busy = false) {
  const box = document.getElementById("update-status");
  if (!box) return;
  box.className = `status-box ${kind}`;
  box.innerHTML = busy
    ? `<span class="loading-inline"><span class="spinner" aria-hidden="true"></span><span>${esc(msg)}</span></span>`
    : esc(msg);
  box.hidden = false;
}

function watchUpdate() {
  stopUpdateWatch();
  let sawDown = false;
  const started = Date.now();
  updateTimer = setInterval(async () => {
    let view = null;
    try {
      view = await api("/api/settings/updates");
    } catch {
      sawDown = true;
      if (Date.now() - started > 45000) {
        stopUpdateWatch();
        showUpdateStatus("err", "The server did not come back. Refresh this page in a moment.");
      } else {
        showUpdateStatus("info", "The server is restarting…", true);
      }
      return;
    }
    paintUpdate(view);
    if (view.state === "restarting" || sawDown) {
      try {
        const health = await fetch("/api/health", { cache: "no-store" });
        if (health.ok && sawDown) {
          stopUpdateWatch();
          location.reload();
          return;
        }
        if (!health.ok) sawDown = true;
      } catch {
        sawDown = true;
      }
      showUpdateStatus("info", "The server is restarting. This page will reload when it is back.", true);
      return;
    }
    if (view.state === "failed" || view.state === "refused") {
      stopUpdateWatch();
      showUpdateStatus("err", view.message || "The update did not finish.");
      return;
    }
    if (view.state === "idle") stopUpdateWatch();
  }, 700);
}

function wireUpdates(initial) {
  stopUpdateWatch();
  const auto = document.getElementById("update-auto");
  const repo = document.getElementById("update-repo");
  auto.checked = Boolean(initial.auto_check);
  repo.value = initial.repo || initial.default_repo || "";
  paintUpdate(initial);
  if (initial.error || initial.state === "failed" || initial.state === "refused") {
    showUpdateStatus("err", initial.message);
  }

  document.getElementById("update-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showUpdateStatus("info", "Saving…", true);
    try {
      const saved = await api("/api/settings/updates", {
        method: "PUT",
        body: { auto_check: auto.checked, repo: repo.value.trim() },
      });
      paintUpdate(saved);
      showUpdateStatus("ok", "Update settings saved. The daily check only looks — it never installs.");
      toast("Update settings saved");
    } catch (ex) {
      showUpdateStatus("err", ex.message);
    }
  });

  document.getElementById("update-check").addEventListener("click", async () => {
    showUpdateStatus("info", "Asking GitHub for the latest published version…", true);
    try {
      const view = await api("/api/settings/updates/check", { method: "POST" });
      paintUpdate(view);
      showUpdateStatus(view.update_available ? "info" : view.error ? "err" : "ok", view.message || "Check finished.");
      await ensureConfig(true);
    } catch (ex) {
      showUpdateStatus("err", ex.message);
    }
  });

  document.getElementById("update-apply").addEventListener("click", async () => {
    if (!window.confirm("Install the published update and restart this server?")) return;
    showUpdateStatus("info", "Starting the update…", true);
    try {
      const view = await api("/api/settings/updates/apply", { method: "POST" });
      paintUpdate(view);
      showUpdateStatus("info", "Working. This page will show each step.", true);
      watchUpdate();
    } catch (ex) {
      showUpdateStatus("err", ex.message);
    }
  });

  if (initial.state === "updating" || initial.state === "restarting" || initial.state === "checking") {
    watchUpdate();
  }
}

let retryOnOnline = false; // the screen on show failed to load for lack of a connection

async function route() {
  navToken += 1;
  const left = screenGuard();
  retryOnOnline = false;
  stopPoll();
  stopUpdateWatch();
  if (dialog.open) dialog.close();
  const hash = location.hash || "#/queue";
  const parts = hash.replace(/^#\//, "").split("/");
  try {
    if (parts[0] === "login") return renderLogin();
    if (parts[0] === "new") return await renderNew();
    if (parts[0] === "records") return await renderRecords();
    if (parts[0] === "settings") return await renderSettings();
    if (parts[0] === "case" && parts[1]) {
      if (parts[2] === "call") return await renderCall(parts[1]);
      if (parts[2] === "log") return await renderLog(parts[1]);
      return await renderReview(parts[1]);
    }
    return await renderQueue();
  } catch (e) {
    if (left()) return undefined;
    if (e instanceof ApiError && e.status === 401) return renderLogin();
    if (e instanceof NetworkError) return renderUnreachable();
    app.innerHTML = `<section class="card"><p class="err">${esc(e.message)}</p></section>`;
    return undefined;
  }
}

function renderUnreachable() {
  retryOnOnline = true;
  app.innerHTML = `<section class="card" data-testid="unreachable">
    <p class="err" style="margin:0 0 10px">Can't reach the Open P2P server. Check the connection, then try again.</p>
    <button class="btn primary" type="button" id="retry-load">Try again</button></section>`;
  document.getElementById("retry-load").addEventListener("click", route);
}

window.addEventListener("online", () => {
  if (pollNow) pollNow();
  else if (retryOnOnline) route();
});

document.getElementById("signout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" });
  state.config = null;
  state.queue = null;
  state.queueWanted = QUEUE_PAGE_SIZE;
  location.hash = "#/login";
});

window.addEventListener("hashchange", route);
route();
