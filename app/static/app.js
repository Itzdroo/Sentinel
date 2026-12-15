const state = {
  payload: null,
  mode: "sankey",
  showAllNodes: false,
  legendDismissed: false,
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
    }
  } catch (error) {
    // Keep the default Ethereum option when the chain list cannot be loaded.
  }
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
      renderChart(state.payload);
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
    renderChart(state.payload);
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
    // Default showAllNodes to false for Incident Response profile
    state.showAllNodes = data.metadata?.analysis_profile !== "incident_response";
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
  renderReport(payload.report);
  renderFindings(payload.anomalies || []);
  renderWarnings(payload.metadata?.warnings || []);
  renderGraphBanner(payload);
  renderChart(payload);
}

function renderGraphBanner(payload) {
  const metadata = payload.metadata || {};
  const shownNodes = metadata.visible_graph_node_count || metadata.graph_node_count || 0;
  const fullNodes = metadata.full_graph_node_count || metadata.graph_node_count || shownNodes;
  const hiddenNodes = Math.max(0, fullNodes - shownNodes);
  const visibleWallets = (payload.nodes || []).filter((node) => node.kind === "wallet").length;
  const visibleTxs = (payload.nodes || []).filter((node) => node.kind === "transaction").length;
  const timelineStart = metadata.timeline_start_at ? new Date(metadata.timeline_start_at).toLocaleString() : null;
  const timelineEnd = metadata.timeline_end_at ? new Date(metadata.timeline_end_at).toLocaleString() : null;
  graphBanner.className = "graph-banner";
  graphBanner.replaceChildren();

  const titleRow = document.createElement("div");
  titleRow.style.display = "flex";
  titleRow.style.alignItems = "center";
  titleRow.style.justifyContent = "space-between";

  const title = document.createElement("strong");
  title.textContent = payload.report?.title || "Graph";

  // Feature 1: Filter toggle button
  const toggleBtn = document.createElement("button");
  toggleBtn.className = `filter-toggle-btn ${!state.showAllNodes ? "filtered" : ""}`;
  const totalCount = payload.nodes?.length || 0;

  const displayPayload = filterPayloadData(payload, state.showAllNodes);
  const signalCount = displayPayload.nodes?.length || 0;

  toggleBtn.innerHTML = state.showAllNodes
    ? `<span>Show Signal Only (${signalCount})</span>`
    : `<span>Filtered View (${signalCount}/${totalCount} nodes) — Show All</span>`;

  toggleBtn.addEventListener("click", () => {
    state.showAllNodes = !state.showAllNodes;
    renderGraphBanner(payload);
    renderChart(payload);
  });

  titleRow.append(title, toggleBtn);

  const summary = document.createElement("span");
  const timelineText = timelineStart || timelineEnd ? ` Timeline: ${timelineStart || "start"} to ${timelineEnd || "end"}.` : "";
  const viewText = `CCTV view: ${visibleWallets} wallet clues and ${visibleTxs} transaction hops.`;
  summary.textContent = `${payload.report?.summary || "No summary available."}${timelineText} ${viewText}${hiddenNodes ? ` Hidden background nodes: ${hiddenNodes}.` : ""}`;
  graphBanner.append(titleRow, summary);
}

function renderMlRisk(ml) {
  const panel = document.querySelector("#ml-panel");
  const hopBox = document.querySelector("#ml-exit-hop");
  const list = document.querySelector("#ml-ranking");
  const note = document.querySelector("#ml-note");
  if (!panel || !hopBox || !list || !note) return;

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

  list.replaceChildren(...(ml.ranking || []).map(renderRankRow));
  note.textContent = `Ranking signal, not a probability. ${ml.note}`;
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

function renderReport(report) {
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
        renderReport(report);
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

    report.ranked_dispersal_candidates.forEach((cand) => {
      const card = document.createElement("div");
      card.className = `candidate-card ${cand.is_exchange ? "exchange" : ""}`;
      card.innerHTML = `
        <div class="candidate-rank-badge">${cand.rank}</div>
        <div class="candidate-info">
          <div class="candidate-addr">${formatAddress(cand.address)}</div>
          <div class="candidate-justification">${escapeHtml(cand.justification)}</div>
        </div>
        <div class="candidate-score-badge">${Math.round(cand.score * 100)}% Score</div>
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

function renderFindings(findings) {
  const unique = dedupeFindings(findings);
  if (!unique.length) {
    anomalyList.className = "finding-list muted";
    anomalyList.textContent = "None";
    return;
  }
  anomalyList.className = "finding-list";
  anomalyList.replaceChildren(...unique.map((finding) => {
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
    return item;
  }));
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

function renderChart(rawPayload) {
  if (!rawPayload.nodes?.length || !rawPayload.links?.length) {
    chart.className = "chart empty-state";
    chart.textContent = "No transfer flow found";
    hideGraphPopup();
    return;
  }

  const payload = filterPayloadData(rawPayload, state.showAllNodes);

  if (state.mode === "node-link") {
    renderNodeLink(payload);
  } else {
    renderSankey(payload);
  }

  renderLegendOverlay();
}

function renderSankey(payload) {
  const { width, height } = chartSize();
  const { svg, viewport } = resetSvg(width, height);
  const nodes = payload.nodes.map((node) => ({ ...node }));
  const links = payload.links
    .filter((link) => link.value > 0 && nodes[link.source] && nodes[link.target])
    .map((link) => ({ ...link }));

  try {
    const layout = d3.sankey()
      .nodeWidth(18)
      .nodePadding(14)
      .nodeSort(null)
      .extent([[24, 24], [width - 24, height - 24]]);
    const graph = layout({ nodes, links });
    const maxValue = d3.max(graph.links, (link) => link.value) || 1;
    const linkColor = d3.scaleSequentialLog(d3.interpolatePuBuGn).domain([Math.max(maxValue, 1e-12), 1e-12]);

    viewport.append("g")
      .attr("fill", "none")
      .selectAll("path")
      .data(graph.links)
      .join("path")
      .attr("class", "graph-link")
      .attr("d", d3.sankeyLinkHorizontal())
      .attr("stroke", (link) => linkColor(Math.max(link.value, 1e-12)))
      .attr("stroke-width", (link) => Math.max(1.5, link.width))
      .attr("stroke-opacity", 0.55)
      .append("title")
      .text((link) => linkTooltip(link));

    const node = viewport.append("g")
      .selectAll("g")
      .data(graph.nodes)
      .join("g")
      .attr("class", "sankey-node");

    node.append("rect")
      .attr("x", (item) => item.x0)
      .attr("y", (item) => item.y0)
      .attr("height", (item) => Math.max(1, item.y1 - item.y0))
      .attr("width", (item) => item.x1 - item.x0)
      .attr("rx", 3)
      .attr("fill", (item) => nodeFill(item, payload))
      .attr("stroke", "#1e2428")
      .attr("stroke-opacity", 0.25)
      .append("title")
      .text((item) => nodeTooltip(item));

    node.append("text")
      .attr("class", "node-label")
      .attr("x", (item) => item.x0 < width / 2 ? item.x1 + 8 : item.x0 - 8)
      .attr("y", (item) => (item.y0 + item.y1) / 2)
      .attr("dy", "0.35em")
      .attr("text-anchor", (item) => item.x0 < width / 2 ? "start" : "end")
      .text((item) => nodeLabel(item));

    bindNodeInteractions(node, payload);
  } catch (error) {
    renderNodeLink(payload);
  }
}

function renderNodeLink(payload) {
  const { width, height } = chartSize();
  const { viewport } = resetSvg(width, height);
  const nodes = payload.nodes.map((node) => ({ ...node }));
  const links = payload.links
    .filter((link) => link.value > 0 && nodes[link.source] && nodes[link.target])
    .map((link) => ({
      ...link,
      source: nodes[link.source].id,
      target: nodes[link.target].id,
    }));
  const maxValue = d3.max(links, (link) => link.value) || 1;
  const widthScale = d3.scaleSqrt().domain([0, maxValue]).range([1.5, 8.5]);

  const link = viewport.append("g")
    .attr("stroke", "#667077")
    .attr("stroke-opacity", 0.45)
    .selectAll("line")
    .data(links)
    .join("line")
    .attr("stroke-width", (item) => widthScale(item.value));

  link.append("title").text((item) => linkTooltip(item));

  const node = viewport.append("g")
    .selectAll("g")
    .data(nodes)
    .join("g")
    .attr("class", "node-group")
    .call(dragSimulation());

  node.append("circle")
    .attr("r", (item) => Math.max(7, Math.min(20, Math.sqrt((item.total_in || 0) + (item.total_out || 0)) + 6)))
    .attr("fill", (item) => nodeFill(item, payload))
    .attr("stroke", "#1e2428")
    .attr("stroke-opacity", 0.25);

  node.append("title")
    .text((item) => nodeTooltip(item));

  node.append("text")
    .attr("class", "node-label")
    .attr("x", 14)
    .attr("y", 4)
    .text((item) => nodeLabel(item));

  if (state.simulation) {
    state.simulation.stop();
  }

  const simulation = d3.forceSimulation(nodes)
    .force("link", d3.forceLink(links).id((item) => item.id).distance(120).strength(0.35))
    .force("charge", d3.forceManyBody().strength(-420))
    .force("center", d3.forceCenter(width / 2, height / 2))
    .force("collide", d3.forceCollide().radius(32))
    .on("tick", () => {
      link
        .attr("x1", (item) => item.source.x)
        .attr("y1", (item) => item.source.y)
        .attr("x2", (item) => item.target.x)
        .attr("y2", (item) => item.target.y);
      node.attr("transform", (item) => `translate(${item.x},${item.y})`);
    });
  state.simulation = simulation;

  bindNodeInteractions(node, payload);

  function dragSimulation() {
    function dragstarted(event, item) {
      if (!event.active) {
        simulation.alphaTarget(0.3).restart();
      }
      item.fx = item.x;
      item.fy = item.y;
    }
    function dragged(event, item) {
      item.fx = event.x;
      item.fy = event.y;
    }
    function dragended(event, item) {
      if (!event.active) {
        simulation.alphaTarget(0);
      }
      item.fx = null;
      item.fy = null;
    }
    return d3.drag().on("start", dragstarted).on("drag", dragged).on("end", dragended);
  }
}

function getNodeRiskCategory(item, payload) {
  if (item.kind === "transaction") return "transaction";
  const targetAddress = (payload?.metadata?.target || "").toLowerCase();
  if (item.id.toLowerCase() === targetAddress) return "root";

  const isHighRisk = (item.risk_score || 0) >= 0.75 ||
    item.tags?.includes("anomaly_path") ||
    item.tags?.includes("peeling_chain") ||
    item.tags?.includes("splitter_mixer") ||
    item.tags?.includes("liquidity_drain") ||
    item.tags?.includes("flash_loan");

  if (isHighRisk) return "high";

  const isExchange = item.role === "exchange_candidate" ||
    item.role === "bridge_candidate" ||
    item.tags?.includes("exchange_candidate") ||
    item.tags?.includes("bridge_candidate");

  if (isExchange) return "exchange";

  return "standard";
}

function getNodeFillColor(category) {
  switch (category) {
    case "root": return "#2563eb";
    case "high": return "#dc2626";
    case "exchange": return "#d97706";
    case "standard": return "#64748b";
    case "transaction": return "#334155";
    default: return "#64748b";
  }
}

function nodeFill(item, payload) {
  const category = getNodeRiskCategory(item, payload);
  return getNodeFillColor(category);
}

function filterPayloadData(payload, showAll) {
  if (showAll || !payload?.nodes?.length) return payload;

  const targetAddress = (payload.metadata?.target || "").toLowerCase();
  const signalNodeIds = new Set();

  payload.nodes.forEach((node) => {
    const cat = getNodeRiskCategory(node, payload);
    if (cat === "root" || cat === "high" || cat === "exchange") {
      signalNodeIds.add(node.id.toLowerCase());
    }
  });

  if (!signalNodeIds.size) {
    payload.nodes.slice(0, 10).forEach((node) => signalNodeIds.add(node.id.toLowerCase()));
  }

  const links = payload.links || [];
  links.forEach((link) => {
    const srcId = (typeof link.source === "object" ? link.source.id : payload.nodes[link.source]?.id || "").toLowerCase();
    const tgtId = (typeof link.target === "object" ? link.target.id : payload.nodes[link.target]?.id || "").toLowerCase();
    if (signalNodeIds.has(srcId) || signalNodeIds.has(tgtId)) {
      if (srcId) signalNodeIds.add(srcId);
      if (tgtId) signalNodeIds.add(tgtId);
    }
  });

  const filteredNodes = payload.nodes.filter((n) => signalNodeIds.has(n.id.toLowerCase()));
  const filteredNodeIdSet = new Set(filteredNodes.map((n) => n.id));
  const nodeIndexMap = new Map(filteredNodes.map((n, idx) => [n.id, idx]));

  const filteredLinks = links
    .filter((link) => {
      const srcId = typeof link.source === "object" ? link.source.id : payload.nodes[link.source]?.id;
      const tgtId = typeof link.target === "object" ? link.target.id : payload.nodes[link.target]?.id;
      return filteredNodeIdSet.has(srcId) && filteredNodeIdSet.has(tgtId);
    })
    .map((link) => {
      const srcId = typeof link.source === "object" ? link.source.id : payload.nodes[link.source]?.id;
      const tgtId = typeof link.target === "object" ? link.target.id : payload.nodes[link.target]?.id;
      return {
        ...link,
        source: nodeIndexMap.get(srcId),
        target: nodeIndexMap.get(tgtId),
      };
    });

  return {
    ...payload,
    nodes: filteredNodes,
    links: filteredLinks,
  };
}

function renderLegendOverlay() {
  if (state.legendDismissed) return;

  const existing = chart.querySelector(".graph-legend");
  if (existing) existing.remove();

  const legend = document.createElement("div");
  legend.className = "graph-legend";
  legend.innerHTML = `
    <div class="graph-legend-title">
      <span>Risk Legend</span>
      <button class="graph-legend-close" title="Dismiss legend">&times;</button>
    </div>
    <div class="legend-item"><span class="legend-dot root"></span> Root Target</div>
    <div class="legend-item"><span class="legend-dot high"></span> High Severity Finding</div>
    <div class="legend-item"><span class="legend-dot exchange"></span> Exchange / Bridge Touchpoint</div>
    <div class="legend-item"><span class="legend-dot standard"></span> Standard Recipient</div>
  `;

  legend.querySelector(".graph-legend-close").addEventListener("click", () => {
    state.legendDismissed = true;
    legend.remove();
  });

  chart.append(legend);
}

function highlightAndCenterNode(address) {
  if (!state.svg || !address) return;
  const targetLower = address.toLowerCase();

  state.svg.selectAll(".pulsing-ring").remove();

  if (state.mode === "node-link") {
    const nodeSelection = state.svg.selectAll("g.node-group");
    let targetData = null;

    nodeSelection.each(function (d) {
      if (d && d.id && d.id.toLowerCase() === targetLower) {
        targetData = d;
        const group = d3.select(this);
        group.append("circle")
          .attr("class", "pulsing-ring")
          .attr("cx", 0)
          .attr("cy", 0)
          .attr("r", 12);
      }
    });

    if (targetData && state.zoom && (targetData.x !== undefined)) {
      const { width, height } = chartSize();
      const scale = 1.5;
      const transform = d3.zoomIdentity
        .translate(width / 2 - targetData.x * scale, height / 2 - targetData.y * scale)
        .scale(scale);
      state.svg.transition().duration(600).call(state.zoom.transform, transform);
    }
  } else {
    const nodeSelection = state.svg.selectAll("g.sankey-node");
    nodeSelection.each(function (d) {
      if (d && d.id && d.id.toLowerCase() === targetLower) {
        const group = d3.select(this);
        const rect = group.select("rect");
        if (!rect.empty()) {
          rect.transition().duration(200)
            .attr("stroke", "#dc2626")
            .attr("stroke-width", 3)
            .transition().duration(2000)
            .attr("stroke", "#1e2428")
            .attr("stroke-width", 1);
        }
      }
    });
  }
}

function resetSvg(width, height) {
  chart.className = "chart";
  chart.replaceChildren();
  hideGraphPopup();
  if (state.simulation) {
    state.simulation.stop();
    state.simulation = null;
  }
  const svg = d3.select(chart)
    .append("svg")
    .attr("viewBox", [0, 0, width, height])
    .attr("role", "img");
  const viewport = svg.append("g");
  const zoom = d3.zoom()
    .scaleExtent([0.25, 5])
    .on("zoom", (event) => viewport.attr("transform", event.transform));
  svg.call(zoom);
  state.svg = svg;
  state.zoom = zoom;
  return { svg, viewport };
}

function chartSize() {
  const rect = chart.getBoundingClientRect();
  return {
    width: Math.max(640, Math.floor(rect.width || 640)),
    height: Math.max(420, Math.floor(rect.height || 420)),
  };
}

function linkTooltip(link) {
  const tx = link.tx_hashes?.length ? link.tx_hashes.slice(0, 5).join("\n") : link.tx_hash;
  return `${link.token} ${formatAmount(link.value)}\nTransfers: ${link.transfer_count}\n${tx}`;
}

function nodeTooltip(item) {
  const role = item.role ? `\nRole: ${titleCase(item.role)}` : "";
  const risk = item.risk_score ? `\nRisk: ${Math.round(item.risk_score * 100)}%` : "";
  const subtitle = item.subtitle ? `\n${item.subtitle}` : "";
  const hint = item.report_hint ? `\n${item.report_hint}` : "";
  return `${item.id}${subtitle}\nIn: ${formatAmount(item.total_in)}\nOut: ${formatAmount(item.total_out)}${role}${risk}${hint}`;
}

function nodeLabel(item) {
  if (item.kind === "transaction") {
    return `${item.label || formatAddress(item.id)}`;
  }
  if (!item.risk_score && !item.role) {
    return "";
  }
  if (item.role) {
    return `${formatAddress(item.id)} [${roleShort(item.role)}]`;
  }
  return formatAddress(item.id);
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
  return {
    report_version: payload.report?.report_version || payload.metadata?.report_version || "1.1.0",
    metadata: payload.metadata,
    report: payload.report,
    anomalies: payload.anomalies,
    nodes: payload.nodes,
    links: payload.links,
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
    <title>${escapeHtml(report.title || "Investigation Report")} - Sentinel</title>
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
      <span>Sentinel - crypto flow analysis</span>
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

    <h2>Anomalies</h2>
    ${findings.length ? `<ul>${findings.join("")}</ul>` : `<p class="muted">No anomaly findings.</p>`}

    <h2>Warnings</h2>
    ${list(metadata.warnings, "No warnings.")}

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
  graphPopup.innerHTML = `
    <strong>${escapeHtml(item.kind === "transaction" ? "Transaction" : "Wallet")}</strong>
    <div class="popup-title">${escapeHtml(item.label || item.id)}</div>
    <div class="popup-subtitle">${escapeHtml(item.subtitle || item.detail || "")}</div>
    <div class="popup-line">${escapeHtml(item.report_hint || report.summary || "")}</div>
    <div class="popup-meta">Role: ${escapeHtml(item.role || "clue")}</div>
    <div class="popup-meta">Risk: ${Math.round((item.risk_score || 0) * 100)}%</div>
    <div class="popup-meta">Type: ${escapeHtml(item.kind || "wallet")}</div>
    <div class="popup-meta">Report: ${escapeHtml(report.title || "Investigation")}</div>
    <div class="popup-meta">Mode: ${escapeHtml(titleCase(metadata.analysis_profile || ""))}</div>
  `;
  moveGraphPopup(event, item);
}

function moveGraphPopup(event) {
  if (!graphPopup) {
    return;
  }
  const bounds = chart.getBoundingClientRect();
  const popupWidth = 260;
  const popupHeight = 200;
  const [xPoint, yPoint] = d3.pointer(event, chart);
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
