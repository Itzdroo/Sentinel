const state = {
  payload: null,
  mode: "sankey",
  focusDepth: 2,
  expanded: new Set(),
  pinned: new Set(),
  selected: null,
  graph: null,
  positions: null,
  transform: null,
  legendDismissed: false,
  sankeySummary: null,
  candidateListExpanded: false,
  selectedCandidate: null,
  svg: null,
  zoom: null,
  simulation: null,
};

const form = document.querySelector("#analyze-form");
const statusPill = document.querySelector("#status-pill");
const submitButton = document.querySelector("#submit-button");
const chart = document.querySelector("#chart");
const chartFrame = document.querySelector(".chart-frame");
const workspacePanel = document.querySelector(".workspace");
const statsGrid = document.querySelector("#stats-grid");
const anomalyList = document.querySelector("#anomaly-list");
const warningList = document.querySelector("#warning-list");
const resetZoomButton = document.querySelector("#reset-zoom");
const modeButtons = Array.from(document.querySelectorAll("[data-mode]"));
const featureCards = Array.from(document.querySelectorAll("[data-profile]"));
const analysisProfileInput = document.querySelector("#analysis-profile");
const reportPanel = document.querySelector("#report-panel");
const exportReportButton = document.querySelector("#export-report");
const exportFormat = document.querySelector("#export-format");
const graphBanner = document.querySelector("#graph-banner");
const graphPopup = document.querySelector("#graph-popup");
const cacheInput = document.querySelector("#use-cache");
const chainSelect = document.querySelector("#chain");
const updatesForm = document.querySelector("#updates-form");
const updatesStatus = document.querySelector("#updates-status");

const chainMeta = new Map();

async function loadChains() {
  try {
    const response = await fetch("/api/chains", { headers: { Accept: "application/json" } });
    if (!response.ok) {
      return;
    }
    const data = await response.json();
    const chains = Array.isArray(data.chains) ? data.chains : [];
    const configured = chains.filter((chain) => chain.configured);
    if (!configured.length || !chainSelect) {
      return;
    }
    chainSelect.innerHTML = "";
    for (const chain of configured) {
      const option = document.createElement("option");
      option.value = chain.key;
      option.textContent = chain.display_name;
      chainSelect.appendChild(option);
      chainMeta.set(chain.key, chain);
    }
    applyChainHints(chainSelect.value);
    chainSelect.addEventListener("change", () => applyChainHints(chainSelect.value));
    const windowField = document.querySelector("#window");
    if (windowField) {
      windowField.addEventListener("input", () => renderWindowNote(chainMeta.get(chainSelect.value), windowField.value));
    }
  } catch (error) {
    // Keep the default Ethereum option when the chain list cannot be loaded.
  }
}

/**
 * An address does not look the same on every chain, and neither does a block:
 * two blocks is about 24s on Ethereum and about 6s on TRON. Both hints come
 * from the chain registry so the form matches the chain that is selected.
 */
function applyChainHints(key) {
  const chain = chainMeta.get(key);
  if (!chain) {
    return;
  }
  const targetInput = document.querySelector("#target");
  if (targetInput) {
    targetInput.placeholder = chain.address_hint || "0x...";
    targetInput.minLength = chain.family === "tron" ? 34 : 42;
  }
  const windowInput = document.querySelector("#window");
  // The window is a duration, so switching chain must not carry a block count
  // across: two Ethereum blocks is 24 seconds, which is eight TRON blocks.
  if (windowInput && chain.default_window_seconds != null) {
    windowInput.value = String(chain.default_window_seconds);
  }
  renderWindowNote(chain, windowInput ? windowInput.value : null);
}

/**
 * Say on the form when the chain cannot cover the window that was asked for.
 *
 * The detectors compare block numbers, so a duration becomes a block count, and
 * a fast chain hits the cap: 24s is 2 blocks on Ethereum and 96 slots on
 * Arbitrum, where the search stops at 60. A silently narrower window would mean
 * the findings describe less time than the form says, so the form says it. The
 * payload carries the same warning for anything reading the API.
 */
function renderWindowNote(chain, rawSeconds) {
  const note = document.querySelector("#window-note");
  if (!note || !chain) {
    return;
  }
  const seconds = Number(rawSeconds);
  const blockSeconds = Number(chain.block_seconds) || 12;
  const cap = Number(chain.max_window_blocks) || 0;
  const blocks = seconds > 0 ? Math.round(seconds / blockSeconds) : 0;
  if (!cap || blocks <= cap) {
    note.hidden = true;
    note.textContent = "";
    return;
  }
  const covered = Math.round(cap * blockSeconds * 10) / 10;
  note.hidden = false;
  note.textContent =
    `${formatSeconds(seconds)} is ${blocks} blocks on ${chain.display_name || chain.key}; ` +
    `the search stops at ${cap} blocks, so the findings cover ${formatSeconds(covered)}.`;
}

function formatSeconds(value) {
  return Number.isInteger(value) ? `${value}s` : `${value.toFixed(1)}s`;
}

loadChains();

const cancelButton = document.querySelector("#cancel-button");

let activeRequest = null;

window.addEventListener("DOMContentLoaded", () => {
  if (window.lucide) {
    window.lucide.createIcons();
  }
  revealDemoBanner();
});

async function revealDemoBanner() {
  try {
    const response = await fetch("/api/demo-status", { headers: { Accept: "application/json" } });
    if (!response.ok) return;
    const status = await response.json();
    if (status.public_demo) {
      const banner = document.getElementById("demo-banner");
      if (banner) banner.hidden = false;
      const updatesCard = document.getElementById("updates-card");
      if (updatesCard) updatesCard.hidden = false;
    }
  } catch {
    // Demo banner is informational only; ignore failures.
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  await fetchAnalysis();
});

resetZoomButton.addEventListener("click", () => {
  if (state.svg && state.zoom) {
    state.svg.transition().duration(200).call(state.zoom.transform, d3.zoomIdentity);
  }
});

modeButtons.forEach((button) => {
  button.addEventListener("click", () => {
    state.mode = button.dataset.mode;
    modeButtons.forEach((item) => item.classList.toggle("active", item === button));
    if (state.payload) {
      renderChart(state.payload, { animate: true });
    }
  });
});

featureCards.forEach((button) => {
  button.addEventListener("click", () => {
    analysisProfileInput.value = button.dataset.profile;
    featureCards.forEach((item) => item.classList.toggle("active", item === button));
  });
});

if (updatesForm) {
  updatesForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const emailInput = document.querySelector("#updates-email");
    const button = document.querySelector("#updates-submit");
    updatesStatus.hidden = true;
    button.disabled = true;
    try {
      const response = await fetch("/api/signup", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ email: emailInput.value.trim(), consent: true }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const message =
          data && data.detail && data.detail.message ? data.detail.message : "Something went wrong. Try again.";
        throw new Error(message);
      }
      updatesStatus.textContent = data.already_registered
        ? "You're already on the list."
        : "You're on the list.";
      updatesStatus.classList.remove("error");
      updatesStatus.hidden = false;
      emailInput.value = "";
    } catch (error) {
      updatesStatus.textContent = error.message;
      updatesStatus.classList.add("error");
      updatesStatus.hidden = false;
    } finally {
      button.disabled = false;
    }
  });
}

exportReportButton.addEventListener("click", () => {
  if (!state.payload?.report) {
    return;
  }
  if (exportFormat.value === "pdf") {
    exportPdf(state.payload);
    return;
  }
  downloadJson(buildExportPackage(state.payload), reportFileName(state.payload));
});

cancelButton.addEventListener("click", () => {
  if (activeRequest) {
    activeRequest.abort();
  }
});

window.addEventListener("resize", debounce(() => {
  if (state.payload) {
    renderChart(state.payload, { animate: false });
  }
}, 180));

async function fetchAnalysis() {
  if (activeRequest) {
    activeRequest.abort();
  }
  activeRequest = new AbortController();

  const formData = new FormData(form);
  const params = new URLSearchParams();
  for (const [key, value] of formData.entries()) {
    const trimmed = String(value).trim();
    if (trimmed === "") {
      continue;
    }
    params.set(key, trimmed);
  }
  params.set("use_cache", cacheInput.checked ? "true" : "false");

  setLoading(true);
  setStatus("Loading");
  try {
    const response = await fetch(`/api/analyze?${params.toString()}`, {
      headers: { Accept: "application/json" },
      signal: activeRequest.signal,
    });
    const data = await response.json();
    if (!response.ok) {
      const message = data.detail?.message || data.detail || "Analysis failed";
      throw new Error(message);
    }
    state.payload = data;
    state.expanded.clear();
    state.pinned.clear();
    state.selected = null;
    state.transform = null;
    state.candidateListExpanded = false;
    exportReportButton.disabled = false;
    cancelButton.disabled = true;
    setStatus(data.metadata?.cache_status === "hit" ? "Cached" : "Ready");
    renderPayload(data);
  } catch (error) {
    if (error.name === "AbortError") {
      setStatus("Canceled");
      chart.className = "chart empty-state";
      chart.textContent = "Analysis canceled";
      return;
    }
    setStatus("Error", true);
    exportReportButton.disabled = true;
    chart.className = "chart empty-state";
    chart.textContent = error.message || "Analysis failed";
  } finally {
    activeRequest = null;
    setLoading(false);
    cancelButton.disabled = true;
  }
}

function renderPayload(payload) {
  renderStats(payload);
  renderMlRisk(payload.ml_risk);
  renderReport(payload);
  renderFindings(payload.anomalies || [], payload.rule_outcomes || []);
  renderWarnings(payload.metadata?.warnings || []);
  renderChart(payload);
}

function renderGraphBanner(payload) {
  const metadata = payload.metadata || {};
  const graph = state.graph;
  const totalWallets = graph ? graph.nodes.length : 0;
  const shownWallets = graph ? graph.nodes.filter((node) => visibleWalletIds(graph).has(node.id)).length : 0;
  const opened = state.expanded.size;
  const timelineStart = metadata.timeline_start_at ? new Date(metadata.timeline_start_at).toLocaleString() : null;
  const timelineEnd = metadata.timeline_end_at ? new Date(metadata.timeline_end_at).toLocaleString() : null;
  graphBanner.className = "graph-banner";
  graphBanner.replaceChildren();

  const titleRow = document.createElement("div");
  titleRow.className = "graph-banner-head";

  const title = document.createElement("strong");
  title.textContent = payload.report?.title || "Graph";

  const sankeySummary = state.mode === "sankey" ? state.sankeySummary : null;
  const focusBtn = document.createElement("button");
  focusBtn.type = "button";
  focusBtn.className = "focus-control";
  focusBtn.textContent = sankeySummary
    ? `Sankey: ${sankeySummary.drawn} wallets drawn \u00b7 ${sankeySummary.grouped} grouped \u00b7 ${totalWallets} in the case`
    : `Focus: root + ${state.focusDepth} hop${state.focusDepth === 1 ? "" : "s"} \u00b7 ${shownWallets} of ${totalWallets} wallets`;
  focusBtn.title = "Click a wallet to open its neighbours. Click here to fold the graph back to the default focus.";
  focusBtn.addEventListener("click", () => resetFocus());

  titleRow.append(title, focusBtn);

  const summary = document.createElement("span");
  const timelineText =
    timelineStart || timelineEnd
      ? ` Blocks ${metadata.from_block}-${metadata.to_block}, ${timelineStart || "start"} to ${timelineEnd || "end"}.`
      : "";
  const openedText = opened && opened < 10 ? ` ${opened} wallet${opened === 1 ? "" : "s"} opened by hand.` : "";
  const groupingText = sankeySummary
    ? ` Sankey draws flow downstream of the root: ${sankeySummary.drawn} wallets drawn, ${sankeySummary.grouped} grouped into labelled buckets${
        sankeySummary.undrawn ? `, ${sankeySummary.undrawn} wallets that only send into the first hop are drawn in Node Link` : ""
      }.`
    : "";
  summary.textContent = `${payload.report?.summary || "No summary available."}${timelineText} Click a wallet to open its neighbours.${openedText}${groupingText}`;
  graphBanner.append(titleRow, summary);
}

function renderMlRisk(ml) {
  const panel = document.querySelector("#ml-panel");
  const hopBox = document.querySelector("#ml-exit-hop");
  const list = document.querySelector("#ml-ranking");
  const note = document.querySelector("#ml-note");
  const caveat = document.querySelector("#ml-caveat");
  if (!panel || !hopBox || !list || !note || !caveat) return;

  if (!ml) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  state.exitHop = ml.exit_hop ? ml.exit_hop.address.toLowerCase() : null;
  hopBox.replaceChildren();
  list.replaceChildren();

  if (ml.exit_hop) {
    const eyebrow = document.createElement("span");
    eyebrow.className = "eyebrow";
    eyebrow.textContent = "Exit hop";
    const address = document.createElement("code");
    address.textContent = ml.exit_hop.address;
    const meta = document.createElement("span");
    meta.className = "hop-meta";
    meta.textContent = `${formatAmount(ml.exit_hop.amount)} ${ml.exit_hop.token_symbol} left at block ${ml.exit_hop.block_number}`;
    hopBox.append(eyebrow, address, meta);
  } else {
    const empty = document.createElement("span");
    empty.className = "hop-meta";
    empty.textContent = "No exit hop: every transfer out landed on an exchange or a contract.";
    hopBox.append(empty);
  }

  caveat.textContent = ml.window_only_note || "";
  caveat.hidden = !ml.window_only_note;

  list.replaceChildren(...(ml.ranking || []).map(renderRankRow));
  const recipients = ml.recipients || [];
  if (recipients.length) {
    const heading = document.createElement("li");
    heading.className = "rank-heading";
    const total = ml.recipients_total || recipients.length;
    const shown = total > recipients.length ? ` (${recipients.length} largest of ${total})` : "";
    heading.textContent = `${total} wallet(s) received and did nothing else, so they carry no score${shown}`;
    list.append(heading, ...recipients.map(renderRecipientRow));
  }
  note.textContent = `Ranking signal, not a probability. ${ml.note}`;
}

function renderRecipientRow(row) {
  const item = document.createElement("li");
  item.className = "rank-row rank-recipient";

  const badge = document.createElement("span");
  badge.className = "rank-index";
  badge.textContent = "--";

  const body = document.createElement("div");
  body.className = "rank-body";
  const address = document.createElement("code");
  address.className = "rank-address";
  address.textContent = shortAddress(row.address);
  address.title = row.address;
  const meta = document.createElement("span");
  meta.className = "rank-meta";
  const hops = row.hops_from_exit_hop
    ? ` \u00b7 ${row.hops_from_exit_hop} hop${row.hops_from_exit_hop > 1 ? "s" : ""} from exit`
    : "";
  meta.textContent = `received ${formatAmount(row.amount)} ${row.token_symbol} at block ${row.block_number}${hops}`;
  const why = document.createElement("span");
  why.className = "rank-drivers";
  why.textContent = "received only, not scored";
  body.append(address, meta, why);

  item.append(badge, body);
  return item;
}

function renderRankRow(row) {
  const item = document.createElement("li");
  item.className = "rank-row";

  const index = document.createElement("span");
  index.className = "rank-index";
  index.textContent = String(row.rank).padStart(2, "0");

  const body = document.createElement("div");
  body.className = "rank-body";
  const address = document.createElement("code");
  address.className = "rank-address";
  address.textContent = shortAddress(row.address);
  address.title = row.address;
  const meta = document.createElement("span");
  meta.className = "rank-meta";
  const hops = row.hops_from_exit_hop
    ? ` \u00b7 ${row.hops_from_exit_hop} hop${row.hops_from_exit_hop > 1 ? "s" : ""} from exit`
    : "";
  meta.textContent = `${row.band} risk${hops}`;
  const drivers = document.createElement("span");
  drivers.className = "rank-drivers";
  const ordered = [...(row.drivers || [])].sort((a, b) => b.contribution - a.contribution);
  drivers.textContent = ordered
    .slice(0, 3)
    .map(
      (driver) =>
        `${driver.label} ${formatDriverValue(driver)} ${driver.contribution >= 0 ? "+" : "\u2212"}${Math.abs(driver.contribution).toFixed(2)}`,
    )
    .join(" \u00b7 ");
  body.append(address, meta, drivers);

  const score = document.createElement("span");
  score.className = "rank-score";
  score.textContent = row.score.toFixed(2);
  const scoreLabel = document.createElement("span");
  scoreLabel.textContent = "score";
  score.append(scoreLabel);

  const bar = document.createElement("div");
  bar.className = "rank-bar";
  const fill = document.createElement("i");
  fill.style.setProperty("--score", `${Math.round(row.score * 100)}%`);
  bar.append(fill);

  item.append(index, body, score, bar);
  return item;
}

function dedupeFindings(findings) {
  const seen = new Set();
  return (findings || []).filter((finding) => {
    const key = `${finding.type}|${finding.node || ""}|${finding.description}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function shortAddress(value) {
  const text = String(value || "");
  return text.length > 16 ? `${text.slice(0, 8)}\u2026${text.slice(-6)}` : text;
}

function formatDriverValue(driver) {
  if (["rule_anomaly", "splitter_pattern", "bridge_pattern", "flash_loan_pattern", "exchange_touchpoint"].includes(driver.feature)) {
    return driver.value >= 0.5 ? "yes" : "no";
  }
  return Number(driver.value).toLocaleString(undefined, { maximumFractionDigits: 2 });
}

/**
 * What the traced wallet sent in tokens the trail did not follow.
 *
 * The trail walks one token, so every other token, and every NFT, leaving the
 * root is outside it. Read from the payload's own links, which already carry
 * each transfer's token and asset standard, so this costs no extra work and
 * cannot disagree with what the graph drew.
 */
function rootOutflowsNotFollowed(payload, followedSymbol) {
  const root = String(payload.metadata?.target || "").toLowerCase();
  if (!root) return [];
  const nodes = payload.nodes || [];
  const followed = String(followedSymbol || "").toLowerCase();
  const byToken = new Map();
  (payload.links || []).forEach((link) => {
    const source = nodes[link.source];
    if (!source || String(source.id).toLowerCase() !== root) return;
    const token = String(link.token || "");
    if (token.toLowerCase() === followed) return;
    const key = token || "an unlabelled token";
    const row = byToken.get(key) || { token: key, standard: String(link.asset_standard || ""), count: 0 };
    row.count += 1;
    byToken.set(key, row);
  });
  return [...byToken.values()].sort((a, b) => b.count - a.count);
}

/**
 * What this trace cannot prove, in the words an investigator would use.
 *
 * Coverage, conservation and forward attribution were computed on every case and
 * shipped in the payload while the page showed none of them, so the caveats the
 * product is built on were invisible to the person reading the case. The three
 * answers belong together: what the fetch never reached, which wallet totals do
 * not reconcile, and how much of the value is placed on a specific transfer.
 *
 * One function feeds the report card, the JSON export and the printed report, so
 * the three cannot drift apart. Every line is a plain statement of a limit, and
 * a case with nothing to declare says so rather than staying silent.
 */
function provenanceLines(payload) {
  const lines = [];
  const coverage = payload.coverage || null;
  const conservation = payload.conservation || null;
  const trail = payload.trail || null;

  // A token whose symbol could not be read is reported by the client as a
  // TKN- placeholder. That is a debugging handle, not a word to put in a
  // sentence an investigator reads, so it becomes plain "tokens".
  const tokenLabel = (symbol) => {
    const text = String(symbol || "");
    return !text || text.startsWith("TKN-") ? "tokens" : text;
  };

  if (coverage) {
    const seen = Number(coverage.wallets_discovered) || 0;
    const unqueried = Number(coverage.wallets_not_queried) || 0;
    const share = Number(coverage.inflow_from_unqueried_share) || 0;
    if (unqueried > 0) {
      const percent = Math.round(share * 100);
      lines.push(
        `${unqueried} of the ${seen} wallets this trace saw were never fetched, so nothing below them is proven.` +
          (percent > 0 ? ` ${percent}% of what arrived at the traced wallet came from wallets we did not read.` : ""),
      );
    } else if (seen) {
      lines.push(`All ${seen} wallets this trace saw were fetched.`);
    }
    const truncated = coverage.truncated || [];
    if (truncated.length) {
      const named = truncated.slice(0, 3).map((row) => shortAddress(row.address)).join(", ");
      lines.push(
        `${truncated.length} wallet(s) had their transfer list cut at the row or page budget, so their totals are partial: ` +
          `${named}${truncated.length > 3 ? `, and ${truncated.length - 3} more.` : "."}`,
      );
    }
  }

  if (conservation) {
    const token = tokenLabel(conservation.token_symbol);
    const needing = Number(conservation.wallets_needing_opening_balance) || 0;
    const lookups = Number(conservation.balance_lookups) || 0;
    const unexplained = conservation.unexplained_wallets || [];
    if (needing > 0 && !lookups) {
      lines.push(
        `${needing} wallet(s) move out more ${token} than the transfers we saw bring in. Their balance before the window ` +
          "is not read on this chain, so their conservation is unknown rather than broken.",
      );
    }
    if (unexplained.length) {
      const named = unexplained.slice(0, 3).map((address) => shortAddress(address)).join(", ");
      lines.push(
        `${unexplained.length} wallet(s) still move out more than their opening balance plus inflow explains: ` +
          `${named}${unexplained.length > 3 ? `, and ${unexplained.length - 3} more.` : "."}`,
      );
    }
    if (!needing && !unexplained.length) {
      lines.push(`Every wallet's inflow and outflow reconcile for ${token}, the token carrying most of this case.`);
    }
  }

  if (trail) {
    const hops = (trail.hops || []).length;
    const rootOutflow = Number(trail.root_outflow) || 0;
    const attributed = Number(trail.attributed_value) || 0;
    // The trail walks one token at a time, so every sentence about it names the
    // token it walked. A token whose symbol could not be read arrives as a TKN-
    // placeholder, which is a debugging handle, so it is described instead.
    const symbol = String(trail.token_symbol || "");
    const named = Boolean(symbol) && !symbol.startsWith("TKN-");
    const followed = named ? symbol : "the token carrying most of this case";
    const transferNoun = named ? `${symbol} transfer` : "transfer of it";

    if (hops && rootOutflow > 0) {
      lines.push(
        `Following ${followed}, ${formatAmount(attributed)} of the ${formatAmount(rootOutflow)} that left the traced wallet is ` +
          `placed on a specific transfer, ${trail.attributed_depth} hop(s) out. The rest stops at an earlier hop or is still sitting in a wallet.`,
      );
    } else if (!hops && !rootOutflow) {
      lines.push(
        `The trail follows one token at a time. It followed ${followed}, and no ${transferNoun} out of the traced wallet in this ` +
          `window was above its dust threshold of ${formatAmount(trail.dust_threshold)}, so it placed nothing.`,
      );
    } else if (!hops) {
      lines.push(
        `Following ${followed}, no payout out of the traced wallet could be linked to the inflow that funded it.`,
      );
    }

    // What the wallet moved in tokens the trail did not follow. Without this the
    // line above reads as "the wallet sent nothing", which is what it claimed on
    // a case whose only outflows were twelve NFTs: the walk cannot see them, and
    // saying which value sits outside it is the more useful fact.
    const others = rootOutflowsNotFollowed(payload, symbol);
    if (others.length) {
      const described = others
        .slice(0, 3)
        .map((row) => {
          const nft =
            row.standard === "ERC721" ? " (ERC-721, each counted as one rather than as an amount)" : "";
          return `${row.count} ${row.token} transfer(s)${nft}`;
        })
        .join(", ");
      lines.push(
        `The traced wallet also moved ${described} out of it in this window, which the walk did not follow, so the line ` +
          "above says nothing about where that value went.",
      );
    }
    const dust = (trail.dust_links || []).length;
    if (dust) {
      lines.push(
        `${dust} dust transfer(s) landed within seconds of a large payout from the same wallet. They carry no value worth ` +
          "tracing, but they tie the tagged address to that payout.",
      );
    }
  }

  return lines;
}

function renderReport(payload) {
  const report = payload?.report;
  if (!report) {
    reportPanel.className = "report-panel muted";
    reportPanel.textContent = "None";
    return;
  }
  reportPanel.className = "report-panel";
  const title = document.createElement("strong");
  title.textContent = report.title;
  const summary = document.createElement("p");
  summary.textContent = report.summary;
  const metricGrid = document.createElement("div");
  metricGrid.className = "mini-metrics";

  metricGrid.replaceChildren(...Object.entries(report.key_metrics || {}).map(([key, value]) => {
    const metric = document.createElement("div");
    const label = document.createElement("span");
    const strong = document.createElement("strong");
    label.textContent = titleCase(key);
    strong.textContent = value === null || value === undefined ? "n/a" : String(value);

    // Feature 2: Dispersal Candidate Count card is expandable
    if (key === "dispersal_candidate_count" && report.ranked_dispersal_candidates?.length) {
      metric.classList.add("interactive");
      label.textContent = "Dispersal Candidates ▾";
      metric.title = "Click to toggle ranked candidate list";
      metric.addEventListener("click", () => {
        state.candidateListExpanded = !state.candidateListExpanded;
        renderReport(payload);
      });
    }

    metric.append(label, strong);
    return metric;
  }));

  const highlights = document.createElement("div");
  highlights.className = "report-lines";
  highlights.replaceChildren(...(report.highlights || []).map((line) => {
    const item = document.createElement("p");
    item.textContent = line;
    return item;
  }));

  const actions = document.createElement("div");
  actions.className = "report-lines compact";
  actions.replaceChildren(...(report.recommended_actions || []).map((line) => {
    const item = document.createElement("p");
    item.textContent = line;
    return item;
  }));

  reportPanel.replaceChildren(title, summary, metricGrid);

  // Feature 2: Expandable Candidate List container
  if (state.candidateListExpanded && report.ranked_dispersal_candidates?.length) {
    const candidateContainer = document.createElement("div");
    candidateContainer.className = "dispersal-list-container";

    // The model's ranking above answers "who is next". This list answers "where
    // did the value go", in value order. Printing a second percentage beside the
    // model's score made two different scales look comparable, so this one shows
    // no score and no rank badge, and says what it is.
    const note = document.createElement("p");
    note.className = "dispersal-note";
    note.textContent =
      "Where the value went, in value order: what each wallet received or routed, how many hops from the traced wallet, and whether it touches an exchange or a bridge. This is a structural list, not a risk ranking.";
    candidateContainer.append(note);

    report.ranked_dispersal_candidates.forEach((cand) => {
      const card = document.createElement("div");
      card.className = `candidate-card ${cand.is_exchange ? "exchange" : ""}`;
      card.innerHTML = `
        <div class="candidate-info">
          <div class="candidate-addr">${formatAddress(cand.address)}</div>
          <div class="candidate-justification">${escapeHtml(cand.justification)}</div>
          ${cand.partial ? `<div class="finding-partial">${escapeHtml(cand.partial_note || "Computed from partial transfer data.")}</div>` : ""}
        </div>
      `;

      card.addEventListener("click", () => {
        state.selectedCandidate = cand.address;
        highlightAndCenterNode(cand.address);
      });

      candidateContainer.append(card);
    });

    reportPanel.append(candidateContainer);
  }

  reportPanel.append(highlights, actions);

  // The caveats sit at the end of the card, after the findings and the actions,
  // so they never push a real finding down the page. They are a plain list
  // rather than a warning banner: on most cases one or two of them are true, and
  // a case with nothing to declare still says what was checked.
  const provenance = provenanceLines(payload);
  if (provenance.length) {
    const block = document.createElement("div");
    block.className = "provenance";
    const heading = document.createElement("strong");
    heading.textContent = "What this trace does not prove";
    block.append(heading);
    provenance.forEach((line) => {
      const item = document.createElement("p");
      item.textContent = line;
      block.append(item);
    });
    reportPanel.append(block);
  }
}

function renderStats(payload) {
  const metadata = payload.metadata || {};
  const stats = [
    ["Nodes", metadata.graph_node_count || 0],
    ["Links", metadata.graph_link_count || 0],
    ["Logs", metadata.raw_log_count || 0],
    ["Findings", (payload.anomalies || []).length],
  ];
  statsGrid.replaceChildren(...stats.map(([label, value]) => {
    const item = document.createElement("div");
    const strong = document.createElement("strong");
    const span = document.createElement("span");
    strong.textContent = Number(value).toLocaleString();
    span.textContent = label;
    item.append(strong, span);
    return item;
  }));
}

function renderFindings(findings, outcomes = []) {
  const unique = dedupeFindings(findings);
  const declined = (outcomes || []).filter((outcome) => !outcome.findings && outcome.note);

  if (!unique.length) {
    anomalyList.className = "finding-list muted";
    // An empty panel that looks the same as a clean case is the worst output
    // this tool can give, so say what each rule saw and why it declined.
    if (!declined.length) {
      anomalyList.textContent = "None";
      return;
    }
    anomalyList.replaceChildren(declinedRules(declined));
    return;
  }

  anomalyList.className = "finding-list";
  const items = unique.map(findingItem);
  // The rules that ran and declined are most useful on a case that found
  // something: they say what else was nearly there, and what would have been
  // reported under a different window. They sit below the findings and quieter,
  // so a real finding still leads.
  if (declined.length) {
    items.push(declinedRules(declined));
  }
  anomalyList.replaceChildren(...items);
}

function findingItem(finding) {
  const item = document.createElement("article");
  item.className = `finding ${finding.severity}`;
  const title = document.createElement("strong");
  const wallet = finding.node ? ` - ${shortAddress(finding.node)}` : "";
  title.textContent = `${titleCase(finding.type)} - ${finding.severity}${wallet}`;
  const description = document.createElement("div");
  description.textContent = finding.description;
  const path = document.createElement("code");
  path.textContent = finding.path?.length ? finding.path.join(" -> ") : finding.node || "";
  item.append(title, description, path);
  if (finding.partial) {
    const partial = document.createElement("div");
    partial.className = "finding-partial";
    partial.textContent = finding.partial_note || "Computed from partial transfer data.";
    item.append(partial);
  }
  return item;
}

/** The rules that ran and produced nothing, with the condition that stopped them. */
function declinedRules(declined) {
  const section = document.createElement("section");
  section.className = "declined-rules";
  const heading = document.createElement("h3");
  heading.textContent = "Also checked, no finding";
  section.append(heading);
  declined.forEach((outcome) => {
    const item = document.createElement("article");
    item.className = "declined-rule";
    const title = document.createElement("strong");
    title.textContent = titleCase(outcome.rule);
    const why = document.createElement("div");
    why.textContent = outcome.note;
    item.append(title, why);
    section.append(item);
  });
  return section;
}

function renderWarnings(warnings) {
  if (!warnings.length) {
    warningList.className = "finding-list muted";
    warningList.textContent = "None";
    return;
  }
  warningList.className = "finding-list";
  warningList.replaceChildren(...warnings.map((warning) => {
    const item = document.createElement("article");
    item.className = "finding low";
    item.textContent = warning;
    return item;
  }));
}

/* ------------------------------------------------------------------ graph
 *
 * The payload arrives as a bipartite chain: wallet -> transaction -> wallet.
 * Drawn literally that is a row of spokes, two nodes and two edges for every
 * transfer. buildFlowGraph() folds each transaction into a single
 * wallet-to-wallet edge that keeps its value, its transfer count and its
 * transaction hashes, so the picture reads as money moving between wallets.
 *
 * What gets drawn, and how, follows four rules:
 *   - only the root, the exit hop, wallets carrying a rule finding and the
 *     top five ranked wallets carry a label by default; the rest label on
 *     hover or when selected;
 *   - edge width and opacity track the value moved, and the path curves so
 *     direction reads before the legend does;
 *   - node radius tracks value, fill tracks role, and the rust accent belongs
 *     to the exit hop alone;
 *   - the view opens on the root and its immediate neighbours; clicking a
 *     wallet opens its neighbours too.
 */

function graphMeta(payload) {
  const metadata = payload.metadata || {};
  const root = String(metadata.target || "").toLowerCase();
  const exit = payload.ml_risk?.exit_hop?.address ? String(payload.ml_risk.exit_hop.address).toLowerCase() : null;
  const rankedIndex = new Map();
  (payload.ml_risk?.ranking || []).slice(0, 5).forEach((row, index) => {
    rankedIndex.set(String(row.address || "").toLowerCase(), index + 1);
  });
  const findingWallets = new Set();
  dedupeFindings(payload.anomalies || []).forEach((finding) => {
    if (finding.node) findingWallets.add(String(finding.node).toLowerCase());
  });
  return { root, exit, rankedIndex, findingWallets };
}

function buildFlowGraph(payload) {
  const meta = graphMeta(payload);
  const rawNodes = payload.nodes || [];
  const wallets = new Map();

  rawNodes.forEach((node) => {
    if (node.kind === "transaction") return;
    const id = String(node.id).toLowerCase();
    wallets.set(id, {
      ...node,
      id,
      rawId: node.id,
      flow: Math.abs(Number(node.total_in) || 0) + Math.abs(Number(node.total_out) || 0),
    });
  });

  const edges = new Map();
  const inbound = new Map();
  const outbound = new Map();

  const addEdge = (from, to, value, link) => {
    if (!wallets.has(from) || !wallets.has(to) || from === to) return;
    const key = `${from}|${to}`;
    const amount = Math.abs(Number(value) || 0);
    const existing = edges.get(key);
    if (existing) {
      existing.value += amount;
      existing.count += 1;
      if (link?.tx_hash) existing.txHashes.push(link.tx_hash);
      return;
    }
    edges.set(key, {
      source: from,
      target: to,
      value: amount,
      count: 1,
      txHashes: link?.tx_hash ? [link.tx_hash] : [],
      token: link?.token || "",
    });
  };

  (payload.links || []).forEach((link) => {
    const source = rawNodes[link.source];
    const target = rawNodes[link.target];
    if (!source || !target) return;
    const sourceIsTx = source.kind === "transaction";
    const targetIsTx = target.kind === "transaction";
    if (targetIsTx && !sourceIsTx) {
      inbound.set(target.id, { wallet: String(source.id).toLowerCase(), link });
    } else if (sourceIsTx && !targetIsTx) {
      outbound.set(source.id, { wallet: String(target.id).toLowerCase(), link });
    } else if (!sourceIsTx && !targetIsTx) {
      addEdge(String(source.id).toLowerCase(), String(target.id).toLowerCase(), link.value, link);
    }
  });

  inbound.forEach((entry, txId) => {
    const out = outbound.get(txId);
    if (!out) return;
    addEdge(entry.wallet, out.wallet, out.link.value ?? entry.link.value, out.link);
  });

  const adjacency = new Map();
  edges.forEach((edge) => {
    if (!adjacency.has(edge.source)) adjacency.set(edge.source, new Set());
    if (!adjacency.has(edge.target)) adjacency.set(edge.target, new Set());
    adjacency.get(edge.source).add(edge.target);
    adjacency.get(edge.target).add(edge.source);
  });

  const hops = new Map();
  const parents = new Map();
  if (wallets.has(meta.root)) {
    hops.set(meta.root, 0);
    const queue = [meta.root];
    while (queue.length) {
      const current = queue.shift();
      const next = hops.get(current) + 1;
      (adjacency.get(current) || []).forEach((neighbour) => {
        if (hops.has(neighbour)) return;
        hops.set(neighbour, next);
        parents.set(neighbour, current);
        queue.push(neighbour);
      });
    }
  }
  const unreached = (d3.max(Array.from(hops.values())) ?? 0) + 1;

  const nodes = Array.from(wallets.values()).map((node) => ({
    ...node,
    hops: hops.has(node.id) ? hops.get(node.id) : unreached,
    isRoot: node.id === meta.root,
    isExit: Boolean(meta.exit) && node.id === meta.exit,
    isFinding: meta.findingWallets.has(node.id),
    rank: meta.rankedIndex.get(node.id) || null,
  }));

  return {
    nodes,
    edges: Array.from(edges.values()),
    byId: new Map(nodes.map((node) => [node.id, node])),
    adjacency,
    parents,
    meta,
    payload,
  };
}

function visibleWalletIds(graph) {
  if (!graph) return new Set();
  const visible = new Set();
  graph.nodes.forEach((node) => {
    if (node.hops <= state.focusDepth) visible.add(node.id);
  });
  // A finding or a ranked wallet is the reason to look at the graph, so it is
  // always shown, together with the path that reaches it from the root.
  graph.nodes.forEach((node) => {
    if (!node.isFinding && !node.rank && !node.isExit) return;
    let cursor = node.id;
    let guard = 0;
    while (cursor && !visible.has(cursor) && guard < 40) {
      visible.add(cursor);
      cursor = graph.parents.get(cursor);
      guard += 1;
    }
  });
  state.expanded.forEach((id) => {
    if (!graph.byId.has(id)) return;
    visible.add(id);
    (graph.adjacency.get(id) || []).forEach((neighbour) => visible.add(neighbour));
  });
  state.pinned.forEach((id) => {
    if (graph.byId.has(id)) visible.add(id);
  });
  if (state.selected && graph.byId.has(state.selected)) visible.add(state.selected);
  return visible;
}

function isVenueNode(node) {
  return (
    node.role === "exchange_candidate" ||
    node.role === "bridge_candidate" ||
    node.tags?.includes("exchange_candidate") ||
    node.tags?.includes("bridge_candidate")
  );
}

function nodeRoleClass(node) {
  if (node.isBucket) return "role-bucket";
  if (node.isExit) return "role-exit";
  if (node.isRoot) return "role-root";
  if (node.isFinding) return "role-finding";
  if (isVenueNode(node)) return "role-venue";
  return "role-plain";
}

function labelsByDefault(node) {
  return Boolean(node.isRoot || node.isExit || node.isFinding || node.rank || node.isBucket) || node.id === state.selected;
}

function nodeLabelText(node) {
  if (node.isBucket) return `${node.memberCount} wallets`;
  const address = shortAddress(node.rawId || node.id);
  if (node.isExit) return `exit hop \u00b7 ${address}`;
  if (node.isRoot) return `root \u00b7 ${address}`;
  if (node.rank) return `#${node.rank} ${address}`;
  return address;
}

function placeDefaultLabels(selection, position) {
  // Root, exit hop and the top-ranked wallet are the three annotations the
  // canvas cannot do without: they are placed first and are never dropped,
  // they only move to a free offset. Everything else is dropped rather than
  // drawn over a label or a wallet.
  const order = (node) => {
    if (node.isRoot) return 0;
    if (node.isExit) return 1;
    if (node.rank) return 1 + node.rank;
    if (node.isFinding) return 10;
    return 20;
  };
  const mandatory = (node) => Boolean(node.isRoot || node.isExit || node.rank === 1);
  const placed = [];
  const discs = Array.from(position.entries());

  const boxFor = (node, side, offset) => {
    const anchor = position.get(node.id);
    const text = node.labelText || "";
    const width = text.length * 5.7;
    const left = side === "end" ? anchor.x - node.r - 7 - width : anchor.x + node.r + 7;
    return { left, right: left + width, top: anchor.y - 8 + offset, bottom: anchor.y + 7 + offset };
  };
  const frame = chartSize().width;
  const free = (box, node) =>
    box.left > 2 &&
    box.right < frame - 2 &&
    !placed.some(
      (other) => box.left < other.right && box.right > other.left && box.top < other.bottom && box.bottom > other.top,
    ) &&
    !discs.some(
      ([id, point]) =>
        id !== node.id &&
        box.left < point.x + point.r + 2 &&
        box.right > point.x - point.r - 2 &&
        box.top < point.y + point.r + 2 &&
        box.bottom > point.y - point.r - 2,
    );

  selection
    .filter((node) => labelsByDefault(node))
    .sort((a, b) => order(a) - order(b))
    .each(function (node) {
      const label = d3.select(this).select(".node-label");
      const anchor = position.get(node.id);
      if (!anchor) {
        label.classed("is-shown", false);
        return;
      }
      node.labelText = label.text() || "";
      const sides = anchor.x > chartSize().width - 150 ? ["end", "start"] : ["start", "end"];
      const offsets = [0, -13, 13, -26, 26];
      let chosen = null;
      for (const side of sides) {
        for (const offset of offsets) {
          const box = boxFor(node, side, offset);
          if (free(box, node)) {
            chosen = { side, offset, box };
            break;
          }
        }
        if (chosen) break;
      }
      if (!chosen && mandatory(node)) {
        const side = sides[0];
        chosen = { side, offset: 0, box: boxFor(node, side, 0) };
      }
      if (!chosen) {
        label.classed("is-shown", false);
        return;
      }
      label
        .attr("text-anchor", chosen.side)
        .attr("x", (item) => {
          const point = position.get(item.id);
          return chosen.side === "end" ? -(item.r + 7) : item.r + 7;
        })
        .attr("y", 3.5 + chosen.offset);
      placed.push(chosen.box);
      label.classed("is-shown", true);
    });
}

function prefersReducedMotion() {
  return Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);
}

function renderChart(rawPayload, options = {}) {
  if (!rawPayload?.nodes?.length || !rawPayload?.links?.length) {
    chart.className = "chart empty-state";
    chart.style.height = "";
    chart.style.minHeight = "";
    chart.textContent = "No transfer flow found";
    hideGraphPopup();
    return;
  }

  const graph = buildFlowGraph(rawPayload);
  state.graph = graph;
  const visible = visibleWalletIds(graph);
  const animate = options.animate !== false && !prefersReducedMotion();

  if (state.mode === "node-link") {
    renderNodeLink(graph, visible, animate);
  } else {
    renderSankey(graph, visible, animate);
  }

  renderLegendOverlay();
  renderGraphBanner(rawPayload);
}

function flowRows(nodes, width) {
  const acrossSpan = Math.max(140, width - 34 - 86);
  const widest = d3.max(d3.rollup(nodes, (group) => group.length, (node) => node.hops).values()) || 1;
  const cap = Math.max(4, Math.min(12, (acrossSpan / widest) * 0.42));
  const perRow = Math.max(1, Math.floor(acrossSpan / (2 * cap + 14)));
  const rows = [];
  Array.from(d3.group(nodes, (node) => node.hops).keys())
    .sort((a, b) => a - b)
    .forEach((hop) => {
      const group = nodes.filter((node) => node.hops === hop);
      for (let index = 0; index < group.length; index += perRow) {
        rows.push(group.slice(index, index + perRow));
      }
    });
  return { rows: rows.length, cap };
}

function fitChartHeight(nodes, width) {
  const { rows, cap } = flowRows(nodes, width);
  const wanted = 30 + Math.max(0, rows - 1) * (2 * cap + 34) + 26;
  const height = Math.max(width < 560 ? 260 : 340, Math.min(wanted, 660));
  chart.style.height = `${Math.round(height)}px`;
  chart.style.minHeight = "0px";
}

function layoutFlow(nodes, width, height) {
  // The graph column stays narrow even on a wide screen, so the flow runs top
  // to bottom: the root sits at the top and every hop moves one band down.
  const pad = { top: 30, right: 86, bottom: 26, left: 34 };
  const acrossSpan = Math.max(140, width - pad.left - pad.right);
  const alongSpan = Math.max(120, height - pad.top - pad.bottom);
  const maxFlow = d3.max(nodes, (node) => node.flow) || 1;
  const lanes = Array.from(new Set(nodes.map((node) => node.hops))).sort((a, b) => a - b);
  const grouped = lanes.map((hop) =>
    nodes.filter((node) => node.hops === hop).sort((a, b) => b.flow - a.flow),
  );

  // A busy band wraps into sub-rows, and the radius cap keeps the dots apart.
  const widest = d3.max(grouped, (group) => group.length) || 1;
  const cap = Math.max(3.5, Math.min(12, (acrossSpan / widest) * 0.42));
  const radius = d3.scaleSqrt().domain([0, maxFlow]).range([3, cap]);
  const perRow = Math.max(1, Math.floor(acrossSpan / (2 * cap + 14)));

  const rows = [];
  grouped.forEach((group) => {
    for (let index = 0; index < group.length; index += perRow) {
      rows.push(group.slice(index, index + perRow));
    }
  });

  const position = new Map();
  const rowSpan = rows.length > 1 ? alongSpan / (rows.length - 1) : 0;
  rows.forEach((row, rowIndex) => {
    const y = rows.length > 1 ? pad.top + rowIndex * rowSpan : pad.top + alongSpan / 2;
    row.forEach((node, index) => {
      const r = radius(node.flow);
      node.r = r;
      const x = pad.left + (acrossSpan * (index + 0.5)) / row.length;
      position.set(node.id, { x, y, r });
    });
  });

  return { position, rows: rows.length };
}

function linkPath(source, target) {
  if (!source || !target) return "";
  const dx = target.x - source.x;
  const dy = target.y - source.y;
  const length = Math.hypot(dx, dy) || 1;
  const ux = dx / length;
  const uy = dy / length;
  const x1 = source.x + ux * (source.r + 2);
  const y1 = source.y + uy * (source.r + 2);
  const x2 = target.x - ux * (target.r + 3);
  const y2 = target.y - uy * (target.r + 3);
  if (Math.abs(y2 - y1) < 8) {
    // Two wallets on the same band: bow the edge so it does not hide the row.
    const bow = Math.max(26, Math.abs(x2 - x1) * 0.32);
    return `M${x1},${y1} C${x1},${y1 + bow} ${x2},${y2 + bow} ${x2},${y2}`;
  }
  const mid = (y1 + y2) / 2;
  return `M${x1},${y1} C${x1},${mid} ${x2},${mid} ${x2},${y2}`;
}

function addFlowMarker(svg) {
  svg
    .append("defs")
    .append("marker")
    .attr("id", "flow-arrow")
    .attr("viewBox", "0 -3 6 6")
    .attr("refX", 5.5)
    .attr("refY", 0)
    .attr("markerWidth", 3.2)
    .attr("markerHeight", 3.2)
    .attr("markerUnits", "userSpaceOnUse")
    .attr("orient", "auto")
    .append("path")
    .attr("class", "flow-arrow")
    .attr("d", "M0,-2.2 L4,0 L0,2.2 Z");
}

function renderNodeLink(graph, visible, animate) {
  state.sankeySummary = null;
  const visibleNodes = graph.nodes.filter((node) => visible.has(node.id));
  fitChartHeight(visibleNodes, Math.max(320, Math.floor(chart.getBoundingClientRect().width || 640)));
  const { width, height } = chartSize();
  const { svg, viewport } = resetSvg(width, height);
  addFlowMarker(svg);

  const nodes = graph.nodes.filter((node) => visible.has(node.id));
  const edges = graph.edges.filter((edge) => visible.has(edge.source) && visible.has(edge.target));
  const layout = layoutFlow(nodes, width, height);
  const position = layout.position;
  state.positions = position;

  const maxValue = d3.max(edges, (edge) => edge.value) || 1;
  const widthScale = d3.scaleSqrt().domain([0, maxValue]).range([0.7, 6]);
  const opacityScale = d3.scaleSqrt().domain([0, maxValue]).range([0.13, 0.72]);

  const link = viewport
    .append("g")
    .attr("class", "graph-links")
    .selectAll("path")
    .data(edges, (edge) => `${edge.source}|${edge.target}`)
    .join("path")
    .attr("class", "graph-link")
    .attr("stroke-width", (edge) => widthScale(edge.value))
    .attr("stroke-opacity", (edge) => opacityScale(edge.value))
    .attr("marker-end", "url(#flow-arrow)")
    .attr("d", (edge) => linkPath(position.get(edge.source), position.get(edge.target)));

  link.append("title").text(linkTooltip);

  const node = viewport
    .append("g")
    .attr("class", "graph-nodes")
    .selectAll("g")
    .data(nodes, (item) => item.id)
    .join("g")
    .attr("class", (item) => `node-group ${nodeRoleClass(item)}${item.id === state.selected ? " is-selected" : ""}`)
    .attr("transform", (item) => {
      const point = position.get(item.id);
      return `translate(${point.x},${point.y})`;
    });

  node
    .append("circle")
    .attr("class", "node-dot")
    .attr("r", (item) => item.r)
    .attr("stroke-width", (item) => (item.isRoot ? 2 : 1.1));

  node
    .append("text")
    .attr("class", (item) => `node-label${labelsByDefault(item) ? " is-shown" : ""}`)
    .attr("x", (item) => {
      const point = position.get(item.id);
      return point.x > width - 148 ? -(item.r + 7) : item.r + 7;
    })
    .attr("y", 3.5)
    .attr("text-anchor", (item) => (position.get(item.id).x > width - 148 ? "end" : "start"))
    .text(nodeLabelText);

  node.append("title").text(nodeTooltip);
  placeDefaultLabels(node, position);

  node.call(
    d3
      .drag()
      .on("start", (event, item) => {
        item.dragging = true;
      })
      .on("drag", (event, item) => {
        const point = position.get(item.id);
        point.x = event.x;
        point.y = event.y;
        d3.select(event.sourceEvent.target.parentNode).attr("transform", `translate(${point.x},${point.y})`);
        link.attr("d", (edge) => linkPath(position.get(edge.source), position.get(edge.target)));
      })
      .on("end", (event, item) => {
        item.dragging = false;
      }),
  );

  node.on("click", (event, item) => {
    event.stopPropagation();
    toggleWalletFocus(item.id);
  });

  bindNodeInteractions(node, graph.payload);

  if (animate) {
    link
      .attr("stroke-dasharray", function () {
        const length = this.getTotalLength();
        return `${length} ${length}`;
      })
      .attr("stroke-dashoffset", function () {
        return this.getTotalLength();
      })
      .transition()
      .duration(520)
      .ease(d3.easeCubicOut)
      .attr("stroke-dashoffset", 0)
      .on("end", function () {
        d3.select(this).attr("stroke-dasharray", null);
      });

    node
      .select(".node-dot")
      .attr("r", 0)
      .transition()
      .duration(420)
      .ease(d3.easeCubicOut)
      .attr("r", (item) => item.r);
  }
}

// A Sankey only carries flow that moves downstream, so this view draws the
// root's forward flow and groups the tail of every layer into one labelled
// bucket. Two things make a real case unreadable otherwise: a wallet that only
// receives a few hundred dust deposits (a fan-in the Sankey cannot draw, which
// also stretched one node to the full height of the chart) and a layer of 400
// wallets that each drew a one-pixel bar. The budget keeps the busiest layer
// at nine drawn wallets plus a bucket that says how many wallets it stands for.
const SANKEY_LAYER_BUDGET = 9;
const SANKEY_BUCKET_PREFIX = "group:";
// A traced case spans five orders of magnitude: 3 USDT of dust next to a hub
// that moves half a million in the same window. A linear band makes every
// small flow invisible, so the drawing uses the square root of the value and
// every tooltip keeps the exact amount. The legend says so.
function sankeyScale(value) {
  return Math.sqrt(Math.max(0, Number(value) || 0));
}

function sankeyView(graph, visible) {
  const forward = [];
  graph.edges.forEach((edge) => {
    const from = graph.byId.get(edge.source);
    const to = graph.byId.get(edge.target);
    if (!from || !to || !visible.has(from.id) || !visible.has(to.id)) return;
    if (to.hops === from.hops + 1) forward.push({ edge, from, to });
  });

  const inflow = new Map();
  const outflow = new Map();
  forward.forEach(({ edge, from, to }) => {
    inflow.set(to.id, (inflow.get(to.id) || 0) + edge.value);
    outflow.set(from.id, (outflow.get(from.id) || 0) + edge.value);
  });
  const weight = (id) => Math.max(inflow.get(id) || 0, outflow.get(id) || 0);

  const inDag = new Set();
  forward.forEach(({ from, to }) => {
    inDag.add(from.id);
    inDag.add(to.id);
  });

  // The root, the exit hop, the rule findings and the top-ranked wallets are
  // the reason the graph exists, so they are drawn first together with the
  // path that reaches them; the rest of each layer is filled by value moved.
  const keep = new Set();
  const rootId = graph.meta?.root;
  if (rootId && inDag.has(rootId)) keep.add(rootId);
  const addWithPath = (id) => {
    let cursor = id;
    let guard = 0;
    while (cursor && !keep.has(cursor) && guard < 40) {
      keep.add(cursor);
      cursor = graph.parents.get(cursor);
      guard += 1;
    }
  };
  graph.nodes
    .filter((node) => inDag.has(node.id) && (node.isExit || node.isFinding || (node.rank && node.rank <= 5)))
    .forEach((node) => addWithPath(node.id));

  const opened = new Set();
  graph.nodes.forEach((node) => {
    if (!inDag.has(node.id)) return;
    if (!state.expanded.has(node.id) && state.selected !== node.id) return;
    opened.add(node.id);
    (graph.adjacency.get(node.id) || []).forEach((neighbour) => opened.add(neighbour));
  });
  graph.nodes.filter((node) => opened.has(node.id) && inDag.has(node.id)).forEach((node) => addWithPath(node.id));

  const layers = d3.group(graph.nodes.filter((node) => inDag.has(node.id)), (node) => node.hops);
  Array.from(layers.keys())
    .sort((a, b) => a - b)
    .forEach((hop) => {
      const ranked = layers
        .get(hop)
        .slice()
        .sort((a, b) => Number(opened.has(b.id)) - Number(opened.has(a.id)) || weight(b.id) - weight(a.id));
      let drawn = ranked.filter((node) => keep.has(node.id)).length;
      for (const node of ranked) {
        if (drawn >= SANKEY_LAYER_BUDGET) break;
        if (keep.has(node.id)) continue;
        keep.add(node.id);
        drawn += 1;
      }
    });

  const groups = new Map();
  graph.nodes.forEach((node) => {
    if (!inDag.has(node.id) || keep.has(node.id)) return;
    const bucket = groups.get(node.hops) || { hop: node.hops, members: [] };
    bucket.members.push(node);
    groups.set(node.hops, bucket);
  });

  const idFor = (id, hops) => (keep.has(id) ? id : `${SANKEY_BUCKET_PREFIX}${hops}`);

  const linkMap = new Map();
  forward.forEach(({ edge, from, to }) => {
    const sourceId = idFor(from.id, from.hops);
    const targetId = idFor(to.id, to.hops);
    if (sourceId === targetId) return;
    const key = `${sourceId}|${targetId}`;
    const existing = linkMap.get(key);
    if (existing) {
      existing.value += edge.value;
      existing.count += edge.count || 1;
      if (edge.txHashes?.length) existing.txHashes.push(...edge.txHashes);
      return;
    }
    linkMap.set(key, {
      source: sourceId,
      target: targetId,
      value: edge.value,
      amount: edge.value,
      count: edge.count || 1,
      txHashes: edge.txHashes ? [...edge.txHashes] : [],
      token: edge.token || "",
    });
  });
  const links = Array.from(linkMap.values()).map((link) => ({ ...link, value: sankeyScale(link.amount) }));
  const used = new Set();
  links.forEach((link) => {
    used.add(link.source);
    used.add(link.target);
  });

  const nodes = graph.nodes.filter((node) => keep.has(node.id) && used.has(node.id)).map((node) => ({ ...node }));
  groups.forEach((bucket) => {
    const id = `${SANKEY_BUCKET_PREFIX}${bucket.hop}`;
    if (!used.has(id)) return;
    const members = bucket.members.slice().sort((a, b) => weight(b.id) - weight(a.id));
    nodes.push({
      id,
      rawId: id,
      label: `${members.length} wallets`,
      hops: bucket.hop,
      isBucket: true,
      memberCount: members.length,
      members,
      total_in: members.reduce((sum, member) => sum + (Number(member.total_in) || 0), 0),
      total_out: members.reduce((sum, member) => sum + (Number(member.total_out) || 0), 0),
      value: members.reduce((sum, member) => sum + weight(member.id), 0),
      role: null,
      tags: [],
      risk_score: 0,
      isRoot: false,
      isExit: false,
      isFinding: false,
      rank: null,
    });
  });

  // A drawn wallet can still have inbound transfers from wallets that are not
  // drawn: money moving back into the first hop, which a left-to-right Sankey
  // has nowhere to put. It is counted and named on the node rather than lost.
  const drawnIds = new Set(nodes.map((node) => node.id));
  const hiddenIn = new Map();
  graph.edges.forEach((edge) => {
    const from = graph.byId.get(edge.source);
    const to = graph.byId.get(edge.target);
    if (!from || !to || !visible.has(from.id) || !visible.has(to.id)) return;
    if (!drawnIds.has(to.id) || drawnIds.has(from.id)) return;
    const entry = hiddenIn.get(to.id) || { transfers: 0, wallets: new Set() };
    entry.transfers += edge.count || 1;
    entry.wallets.add(from.id);
    hiddenIn.set(to.id, entry);
  });
  nodes.forEach((node) => {
    if (node.isBucket) {
      const top = node.members.slice(0, 3).map((member) => shortAddress(member.rawId || member.id));
      node.sankeyNote = `Grouped: ${node.memberCount} wallets, ${formatAmount(node.value)} moved${
        top.length ? `, largest ${top.join(", ")}` : ""
      }`;
      return;
    }
    const hidden = hiddenIn.get(node.id);
    if (!hidden) return;
    node.sankeyNote = `${hidden.transfers} transfer${hidden.transfers === 1 ? "" : "s"} in from ${hidden.wallets.size} wallet${
      hidden.wallets.size === 1 ? "" : "s"
    } not drawn here (see Node Link)`;
  });

  const undrawn = graph.nodes.filter((node) => visible.has(node.id) && !inDag.has(node.id));
  return {
    nodes,
    links,
    rooted: Boolean(rootId && inDag.has(rootId)),
    drawn: nodes.filter((node) => !node.isBucket).length,
    grouped: nodes.filter((node) => node.isBucket).reduce((sum, node) => sum + node.memberCount, 0),
    undrawn: undrawn.length,
    total: graph.nodes.length,
  };
}

function renderSankey(graph, visible, animate) {
  chart.style.height = "";
  chart.style.minHeight = "";
  const { width, height } = chartSize();
  const view = sankeyView(graph, visible);
  state.sankeySummary = view;

  // Without a root in the forward flow there is nothing to lay out left to
  // right, so the node-link view draws the case instead.
  if (!view.rooted || !view.links.length || view.nodes.length < 2) {
    renderNodeLink(graph, visible, animate);
    return;
  }

  const { svg, viewport } = resetSvg(width, height);
  const nodes = view.nodes;
  const index = new Map(nodes.map((node, position) => [node.id, position]));
  const links = view.links.map((link) => ({
    ...link,
    source: index.get(link.source),
    target: index.get(link.target),
    value: Math.max(link.value, 1e-9),
  }));

  let laid;
  try {
    laid = d3
      .sankey()
      .nodeWidth(14)
      .nodePadding(16)
      .nodeSort(null)
      .extent([
        [26, 30],
        [width - 26, height - 26],
      ])({ nodes, links });
  } catch (error) {
    renderNodeLink(graph, visible, animate);
    return;
  }

  const maxValue = d3.max(laid.links, (link) => link.value) || 1;
  const opacityScale = d3.scaleSqrt().domain([0, maxValue]).range([0.2, 0.85]);
  const position = new Map();
  laid.nodes.forEach((node) => {
    node.r = 6;
    position.set(node.id, { x: (node.x0 + node.x1) / 2, y: (node.y0 + node.y1) / 2, r: 6 });
  });
  state.positions = position;

  const link = viewport
    .append("g")
    .attr("class", "graph-links")
    .selectAll("path")
    .data(laid.links)
    .join("path")
    .attr("class", "graph-link")
    .attr("d", d3.sankeyLinkHorizontal())
    .attr("stroke-width", (item) => Math.max(1, item.width))
    .attr("stroke-opacity", (item) => opacityScale(item.value));

  link.append("title").text(linkTooltip);

  const node = viewport
    .append("g")
    .attr("class", "graph-nodes")
    .selectAll("g")
    .data(laid.nodes, (item) => item.id)
    .join("g")
    .attr("class", (item) => `node-group sankey ${nodeRoleClass(item)}${item.id === state.selected ? " is-selected" : ""}`);

  node
    .append("rect")
    .attr("class", "node-bar")
    .attr("x", (item) => item.x0)
    .attr("y", (item) => item.y0)
    .attr("width", (item) => item.x1 - item.x0)
    .attr("height", (item) => Math.max(2, item.y1 - item.y0))
    .attr("rx", 2.5);

  node
    .append("text")
    .attr("class", (item) => `node-label${labelsByDefault(item) ? " is-shown" : ""}`)
    .attr("x", (item) => (item.x0 < width / 2 ? item.x1 + 9 : item.x0 - 9))
    .attr("y", (item) => (item.y0 + item.y1) / 2)
    .attr("dy", "0.35em")
    .attr("text-anchor", (item) => (item.x0 < width / 2 ? "start" : "end"))
    .text(nodeLabelText);

  node.append("title").text(nodeTooltip);
  placeSankeyLabels(node, width);

  node.on("click", (event, item) => {
    event.stopPropagation();
    if (item.isBucket) return;
    toggleWalletFocus(item.id);
  });

  bindNodeInteractions(node, graph.payload);

  if (animate) {
    node
      .select(".node-bar")
      .attr("height", 0)
      .transition()
      .duration(480)
      .ease(d3.easeCubicOut)
      .attr("height", (item) => Math.max(2, item.y1 - item.y0));

    link.attr("stroke-opacity", 0).transition().duration(520).ease(d3.easeCubicOut).attr("stroke-opacity", (item) => opacityScale(item.value));
  }
}

// Sankey labels sit beside their bar, so they only collide vertically: keep the
// important ones in priority order and drop the rest rather than stack text.
function placeSankeyLabels(selection, width) {
  const priority = (node) => {
    if (node.isRoot) return 0;
    if (node.isExit) return 1;
    if (node.rank) return 1 + node.rank;
    if (node.isBucket) return 8;
    if (node.isFinding) return 9;
    return 20;
  };
  const placed = [];
  selection
    .sort((a, b) => priority(a) - priority(b))
    .each(function (item) {
      const label = d3.select(this).select(".node-label");
      const text = label.text() || "";
      const anchor = label.attr("text-anchor");
      const x = Number(label.attr("x"));
      const y = Number(label.attr("y"));
      const labelWidth = text.length * 5.7;
      const left = anchor === "end" ? x - labelWidth : x;
      const box = { left, right: left + labelWidth, top: y - 7, bottom: y + 6 };
      const inside = box.left > 2 && box.right < width - 2;
      const clash = placed.some((other) => box.left < other.right && other.left < box.right && box.top < other.bottom && other.top < box.bottom);
      if (!inside || clash) {
        label.classed("is-shown", false);
        return;
      }
      placed.push(box);
      label.classed("is-shown", true);
    });
}

function toggleWalletFocus(id) {
  const graph = state.graph;
  if (!graph || !graph.byId.has(id)) return;
  if (state.selected === id && state.expanded.has(id)) {
    state.expanded.delete(id);
  } else {
    state.expanded.add(id);
  }
  state.selected = id;
  renderChart(state.payload, { animate: false });
}

function resetFocus() {
  state.expanded.clear();
  state.pinned.clear();
  renderChart(state.payload, { animate: false });
}

function renderLegendOverlay() {
  if (state.legendDismissed) return;

  const existing = workspacePanel.querySelector(".graph-legend");
  if (existing) existing.remove();

  const legend = document.createElement("div");
  legend.className = "graph-legend";
  legend.innerHTML = `
    <div class="graph-legend-title">
      <span>Legend</span>
      <button class="graph-legend-close" title="Dismiss legend">&times;</button>
    </div>
    <div class="legend-item"><span class="legend-dot role-root"></span> Root</div>
    <div class="legend-item"><span class="legend-dot role-exit"></span> Exit hop</div>
    <div class="legend-item"><span class="legend-dot role-finding"></span> Rule finding</div>
    <div class="legend-item"><span class="legend-dot role-venue"></span> Exchange / bridge</div>
    <div class="legend-item"><span class="legend-dot role-plain"></span> Wallet</div>
    ${
      state.mode === "sankey" && state.sankeySummary
        ? '<div class="legend-item"><span class="legend-dot role-bucket"></span> Grouped wallets (count on the label)</div>'
        : ""
    }
    <div class="legend-item legend-line"><span></span> ${
      state.mode === "sankey"
        ? "band width = square root of value moved, exact amount on hover"
        : "width and opacity = value moved"
    }</div>
  `;

  legend.querySelector(".graph-legend-close").addEventListener("click", () => {
    state.legendDismissed = true;
    legend.remove();
  });

  workspacePanel.append(legend);
}

function highlightAndCenterNode(address) {
  const id = String(address || "").toLowerCase();
  if (!state.graph || !state.graph.byId.has(id)) return;
  state.selected = id;
  state.pinned.add(id);
  state.expanded.add(id);
  renderChart(state.payload, { animate: false });

  const point = state.positions?.get(id);
  if (!point || !state.svg || !state.zoom) return;
  const { width, height } = chartSize();
  const scale = Math.max(1, state.transform?.k || 1);
  const transform = d3.zoomIdentity
    .translate(width / 2 - point.x * scale, height / 2 - point.y * scale)
    .scale(scale);
  state.svg.transition().duration(420).call(state.zoom.transform, transform);
}

function resetSvg(width, height) {
  chart.className = "chart";
  chart.replaceChildren();
  hideGraphPopup();
  if (state.simulation) {
    state.simulation.stop();
    state.simulation = null;
  }
  const svg = d3
    .select(chart)
    .append("svg")
    .attr("viewBox", [0, 0, width, height])
    .attr("role", "img");
  const viewport = svg.append("g");
  const zoom = d3
    .zoom()
    .scaleExtent([0.4, 4])
    .on("zoom", (event) => {
      viewport.attr("transform", event.transform);
      state.transform = event.transform;
    });
  svg.call(zoom);
  if (state.transform) {
    svg.call(zoom.transform, state.transform);
  }
  state.svg = svg;
  state.zoom = zoom;
  return { svg, viewport };
}

function chartSize() {
  const rect = chart.getBoundingClientRect();
  return {
    width: Math.max(320, Math.floor(rect.width || 640)),
    height: Math.max(320, Math.floor(rect.height || 420)),
  };
}

function linkTooltip(edge) {
  const tx = edge.txHashes?.length ? edge.txHashes.slice(0, 5).join("\n") : "";
  const token = edge.token ? `${edge.token} ` : "";
  return `${token}${formatAmount(edge.amount ?? edge.value)}\nTransfers: ${edge.count}${tx ? `\n${tx}` : ""}`;
}

function nodeTooltip(item) {
  const role = item.role ? `\nRole: ${titleCase(item.role)}` : "";
  const risk = item.risk_score ? `\nRisk: ${Math.round(item.risk_score * 100)}%` : "";
  const subtitle = item.subtitle ? `\n${item.subtitle}` : "";
  const hint = item.report_hint ? `\n${item.report_hint}` : "";
  const note = item.sankeyNote ? `\n${item.sankeyNote}` : "";
  if (item.isBucket) {
    return `${item.memberCount} wallets grouped\nIn: ${formatAmount(item.total_in)}\nOut: ${formatAmount(
      item.total_out,
    )}${note}`;
  }
  return `${item.rawId || item.id}${subtitle}\nIn: ${formatAmount(item.total_in)}\nOut: ${formatAmount(item.total_out)}${role}${risk}${hint}${note}`;
}

function downloadJson(value, fileName) {
  const blob = new Blob([JSON.stringify(value, null, 2)], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = fileName;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(link.href);
}

function reportFileName(payload) {
  const profile = payload.metadata?.analysis_profile || "analysis";
  const target = String(payload.metadata?.target || "target").slice(0, 12).replace(/[^a-zA-Z0-9]/g, "");
  return `${profile}-${target || "target"}-report`;
}

function buildExportPackage(payload) {
  // The export is the artifact an investigator hands to a lawyer, so it carries
  // the same caveats as the screen: what the fetch never reached, which totals
  // are partial, and how much of the value is placed on a specific transfer.
  return {
    report_version: payload.report?.report_version || payload.metadata?.report_version || "1.1.0",
    metadata: payload.metadata,
    report: payload.report,
    anomalies: payload.anomalies,
    nodes: payload.nodes,
    links: payload.links,
    coverage: payload.coverage,
    conservation: payload.conservation,
    trail: payload.trail,
    provenance: provenanceLines(payload),
    // The ranking travels with the case file. It is the one judgement the tool
    // makes, so a handed-over document that omits it is not the case. The caveat
    // travels inside it: ml_risk.note carries the model's own words about what a
    // score is and is not, so the list can never arrive without them.
    ml_risk: payload.ml_risk,
  };
}

function buildReportHtml(payload) {
  const report = payload.report || {};
  const metadata = payload.metadata || {};
  const anomalies = payload.anomalies || [];
  const ml = payload.ml_risk || null;
  const generated = new Date().toLocaleString();

  const hopBlock = ml && ml.exit_hop
    ? `<div class="hop">
         <div class="hop-label">Exit hop</div>
         <div class="hop-addr">${escapeHtml(ml.exit_hop.address)}</div>
         <div class="hop-meta">${escapeHtml(formatAmount(ml.exit_hop.amount))} ${escapeHtml(ml.exit_hop.token_symbol)} left at block ${ml.exit_hop.block_number}</div>
       </div>`
    : `<p class="muted">No exit hop: every transfer out of the traced wallet landed on an exchange or a contract.</p>`;

  const rankingRows = ml && ml.ranking && ml.ranking.length
    ? ml.ranking
        .map((row) => {
          const why = (row.drivers || [])
            .slice(0, 3)
            .map(
              (driver) =>
                `${escapeHtml(driver.label)} ${driver.contribution >= 0 ? "+" : "&minus;"}${Math.abs(driver.contribution).toFixed(2)}`,
            )
            .join(" &middot; ");
          return `<tr>
            <td class="num">${String(row.rank).padStart(2, "0")}</td>
            <td class="addr">${escapeHtml(row.address)}</td>
            <td class="num">${row.score.toFixed(2)}</td>
            <td>${escapeHtml(row.band)}</td>
            <td class="why">${why}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="5" class="muted">No ranked wallets for this case.</td></tr>`;

  const metricCells = Object.entries(report.key_metrics || {})
    .map(([key, value]) => `<div class="metric"><span>${escapeHtml(titleCase(key))}</span>${escapeHtml(String(value))}</div>`)
    .join("");

  const list = (items, fallback) =>
    items && items.length
      ? `<ul>${items.map((line) => `<li>${escapeHtml(line)}</li>`).join("")}</ul>`
      : `<p class="muted">${fallback}</p>`;

  const roles = (report.protocol_roles || []).map(
    (role) =>
      `<li><strong>${escapeHtml(titleCase(role.role))}</strong> <span class="addr">${escapeHtml(role.address)}</span> <span class="muted">${Math.round(role.confidence * 100)}%</span></li>`,
  );
  const findings = dedupeFindings(anomalies).map(
    (finding) =>
      `<li><strong>${escapeHtml(titleCase(finding.type))}</strong> <span class="muted">${escapeHtml(finding.severity)}${
        finding.node ? ` - ${escapeHtml(finding.node)}` : ""
      }</span> ${escapeHtml(finding.description)}</li>`,
  );

  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>${escapeHtml(report.title || "Investigation Report")} - Cupel</title>
    <style>
      @page { size: A4; margin: 18mm 16mm; }
      * { box-sizing: border-box; }
      body {
        margin: 0; padding: 28px 32px 40px;
        background: #faf8f4; color: #17150f;
        font-family: "Inter", "Helvetica Neue", Arial, sans-serif;
        font-size: 11.5px; line-height: 1.55;
      }
      .masthead { display: flex; justify-content: space-between; align-items: baseline;
        border-bottom: 1px solid #17150f; padding-bottom: 10px; }
      .masthead span { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 9px;
        letter-spacing: 0.22em; text-transform: uppercase; color: #6f6a5f; }
      h1 { font-family: "Iowan Old Style", Palatino, Georgia, serif; font-weight: 400;
        font-size: 30px; letter-spacing: -0.02em; margin: 26px 0 6px; }
      .lede { margin: 0 0 18px; color: #6f6a5f; max-width: 62ch; }
      .meta { display: flex; flex-wrap: wrap; gap: 18px; padding: 10px 0 14px;
        border-top: 1px solid #d6cfc1; border-bottom: 1px solid #d6cfc1;
        font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 10px; color: #6f6a5f; }
      .meta b { color: #17150f; font-weight: 500; }
      h2 { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 9.5px;
        letter-spacing: 0.22em; text-transform: uppercase; color: #6f6a5f;
        margin: 26px 0 10px; font-weight: 500; }
      .hop { border-left: 2px solid #b8471f; padding: 4px 0 4px 14px; margin-bottom: 16px; }
      .hop-label { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 9px;
        letter-spacing: 0.22em; text-transform: uppercase; color: #b8471f; }
      .hop-addr { font-family: "Iowan Old Style", Palatino, Georgia, serif; font-size: 18px;
        word-break: break-all; margin: 2px 0; }
      .hop-meta { color: #6f6a5f; font-size: 10.5px; }
      table.rank { width: 100%; border-collapse: collapse; font-size: 10.5px; }
      table.rank th { text-align: left; font-family: ui-monospace, "SF Mono", Menlo, monospace;
        font-size: 8.5px; letter-spacing: 0.16em; text-transform: uppercase; color: #6f6a5f;
        font-weight: 500; padding: 0 8px 6px 0; border-bottom: 1px solid #d6cfc1; }
      table.rank td { padding: 7px 8px 7px 0; border-bottom: 1px solid #e6e0d5; vertical-align: top; }
      .num, .addr { font-family: ui-monospace, "SF Mono", Menlo, monospace; }
      .addr { word-break: break-all; }
      .why { color: #6f6a5f; }
      .metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1px; background: #e6e0d5; }
      .metric { background: #faf8f4; padding: 8px 10px; }
      .metric span { display: block; font-family: ui-monospace, "SF Mono", Menlo, monospace;
        font-size: 8.5px; letter-spacing: 0.16em; text-transform: uppercase; color: #6f6a5f; }
      ul { margin: 0; padding-left: 16px; }
      li { margin-bottom: 4px; }
      .muted { color: #6f6a5f; }
      .caveat { margin-top: 26px; padding-top: 10px; border-top: 1px solid #d6cfc1;
        font-size: 9.5px; color: #6f6a5f; }
      @media print { body { background: #fff; padding: 0; } }
    </style>
  </head>
  <body>
    <div class="masthead">
      <span>Cupel - crypto flow analysis</span>
      <span>${escapeHtml(generated)}</span>
    </div>
    <h1>${escapeHtml(report.title || "Investigation Report")}</h1>
    <p class="lede">${escapeHtml(report.summary || "")}</p>
    <div class="meta">
      <span>Chain <b>${escapeHtml(metadata.chain || "")}</b></span>
      <span>Target <b>${escapeHtml(metadata.target || "")}</b></span>
      <span>Blocks <b>${escapeHtml(String(metadata.from_block))} - ${escapeHtml(String(metadata.to_block))}</b></span>
      <span>Profile <b>${escapeHtml(titleCase(String(metadata.analysis_profile || "")))}</b></span>
    </div>

    <h2>Where the money went</h2>
    ${hopBlock}
    <table class="rank">
      <thead><tr><th>#</th><th>Wallet</th><th>Score</th><th>Band</th><th>Why it ranked</th></tr></thead>
      <tbody>${rankingRows}</tbody>
    </table>

    <h2>Key metrics</h2>
    <div class="metrics">${metricCells}</div>

    <h2>Highlights</h2>
    ${list(report.highlights, "No highlights recorded.")}

    <h2>Recommended actions</h2>
    ${list(report.recommended_actions, "No recommended actions recorded.")}

    <h2>Protocol roles</h2>
    ${roles.length ? `<ul>${roles.join("")}</ul>` : `<p class="muted">No protocol roles identified.</p>`}

    <h2>Findings</h2>
    ${findings.length ? `<ul>${findings.join("")}</ul>` : `<p class="muted">No findings.</p>`}

    <h2>Warnings</h2>
    ${list(metadata.warnings, "No warnings.")}

    <h2>What this trace does not prove</h2>
    ${list(provenanceLines(payload), "No caveats recorded for this case.")}

    <div class="caveat">
      Wallet scores rank suspects for triage. They are a ranking signal, not a probability, and each score
      lists the features that produced it. Rule findings are the substantiated evidence.
    </div>
  </body>
</html>`;
}

function exportPdf(payload) {
  const printWindow = window.open("", "_blank", "width=900,height=1200");
  if (!printWindow) {
    setStatus("Popup blocked", true);
    return;
  }
  printWindow.document.write(buildReportHtml(payload));
  printWindow.document.close();
  printWindow.focus();
  setTimeout(() => printWindow.print(), 400);
}

function formatAmount(value) {
  const number = Number(value || 0);
  if (!Number.isFinite(number)) {
    return "0";
  }
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 6 }).format(number);
}

function formatAddress(address) {
  if (!address || address.length <= 12) {
    return address || "";
  }
  return `${address.slice(0, 6)}...${address.slice(-4)}`;
}

function titleCase(value) {
  return String(value || "")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function roleShort(role) {
  const value = String(role || "");
  if (value === "dispersal_hub") {
    return "DSP";
  }
  if (value === "collector_wallet") {
    return "COL";
  }
  if (value === "exchange_candidate") {
    return "EX";
  }
  if (value === "liquidity_pool_candidate") {
    return "LP";
  }
  if (value === "swap_router_candidate") {
    return "ROUTER";
  }
  return value.slice(0, 4).toUpperCase();
}

function bindNodeInteractions(selection, payload) {
  selection
    .on("mouseenter", (event, item) => showGraphPopup(event, item, payload))
    .on("mousemove", (event, item) => moveGraphPopup(event, item))
    .on("mouseleave", () => hideGraphPopup());
}

function showGraphPopup(event, item, payload) {
  if (!graphPopup) {
    return;
  }
  const report = payload.report || {};
  const metadata = payload.metadata || {};
  graphPopup.classList.remove("hidden");
  if (item.isBucket) {
    graphPopup.innerHTML = `
    <strong>Group of wallets</strong>
    <div class="popup-title">${escapeHtml(`${item.memberCount} wallets`)}</div>
    <div class="popup-line">${escapeHtml(item.sankeyNote || "")}</div>
    <div class="popup-meta">In: ${escapeHtml(formatAmount(item.total_in))}</div>
    <div class="popup-meta">Out: ${escapeHtml(formatAmount(item.total_out))}</div>
    <div class="popup-hint">Switch to Node Link to see each wallet</div>
  `;
    moveGraphPopup(event, item);
    return;
  }
  graphPopup.innerHTML = `
    <strong>${escapeHtml(
      item.isBucket ? "Group of wallets" : item.kind === "transaction" ? "Transaction" : "Wallet",
    )}</strong>
    <div class="popup-title">${escapeHtml(item.label || item.id)}</div>
    <div class="popup-subtitle">${escapeHtml(item.subtitle || item.detail || "")}</div>
    <div class="popup-line">${escapeHtml(item.report_hint || report.summary || "")}</div>
    <div class="popup-meta">Role: ${escapeHtml(item.role || "clue")}</div>
    <div class="popup-meta">Risk: ${Math.round((item.risk_score || 0) * 100)}%</div>
    <div class="popup-meta">Type: ${escapeHtml(item.kind || "wallet")}</div>
    <div class="popup-meta">Report: ${escapeHtml(report.title || "Investigation")}</div>
    <div class="popup-meta">Mode: ${escapeHtml(titleCase(metadata.analysis_profile || ""))}</div>
    <div class="popup-hint">${
      item.isBucket ? "Grouped by value: switch to Node Link to see each wallet" : "Click to open its neighbours"
    }</div>
  `;
  moveGraphPopup(event, item);
}

function moveGraphPopup(event) {
  if (!graphPopup) {
    return;
  }
  const bounds = chartFrame.getBoundingClientRect();
  const popupWidth = 260;
  const popupHeight = 200;
  const [xPoint, yPoint] = d3.pointer(event, chartFrame);
  const x = Math.min(bounds.width - popupWidth - 12, Math.max(12, xPoint + 16));
  const y = Math.min(bounds.height - popupHeight - 12, Math.max(12, yPoint + 16));
  graphPopup.style.left = `${x}px`;
  graphPopup.style.top = `${y}px`;
}

function hideGraphPopup() {
  if (!graphPopup) {
    return;
  }
  graphPopup.classList.add("hidden");
}

function setStatus(text, isError = false) {
  // The header carries no idle badge: it appears only while something is happening.
  const show = Boolean(text) && !["Idle", "Ready"].includes(text);
  statusPill.hidden = !show;
  statusPill.textContent = text;
  statusPill.classList.toggle("error", isError);
}

function setLoading(isLoading) {
  submitButton.disabled = isLoading;
  submitButton.textContent = isLoading ? "Analyzing" : "Analyze Flow";
  cancelButton.disabled = !isLoading;
}

function debounce(callback, delay) {
  let timeoutId;
  return (...args) => {
    window.clearTimeout(timeoutId);
    timeoutId = window.setTimeout(() => callback(...args), delay);
  };
}
