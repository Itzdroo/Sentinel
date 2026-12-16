"use strict";

// The token check page: one address in, one verdict out.
//
// Everything the API returns is rendered as text nodes, never as markup: the
// symbol and the name come from whoever deployed the contract, so they are the
// last strings on this page that should be allowed to become HTML.

const form = document.getElementById("check-form");
const chainSelect = document.getElementById("chain");
const addressInput = document.getElementById("address");
const button = document.getElementById("check-button");
const result = document.getElementById("result");
const protectedList = document.getElementById("protected-list");

const FALLBACK_CHAINS = [{ key: "ethereum", display_name: "Ethereum" }];

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

function addOption(value, label) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  chainSelect.appendChild(option);
}

function setBusy(busy) {
  button.disabled = busy;
  button.textContent = busy ? "Checking..." : "Check token";
}

async function loadChains() {
  let chains = [];
  try {
    const response = await fetch("/api/chains");
    if (response.ok) {
      const data = await response.json();
      chains = (data.chains || []).filter((chain) => chain.configured);
    }
  } catch (error) {
    chains = [];
  }
  if (!chains.length) chains = FALLBACK_CHAINS;
  chains.forEach((chain) => addOption(chain.key, chain.display_name));
  // TRON reads through TronGrid, which needs no RPC key, so it is always offered.
  addOption("tron", "TRON");
}

async function loadProtectedList() {
  try {
    const response = await fetch("/api/token-check/protected");
    if (!response.ok) throw new Error("list unavailable");
    const data = await response.json();
    protectedList.replaceChildren();
    (data.tokens || []).forEach((token) => {
      const row = node("div");
      row.appendChild(node("code", null, token.symbol));
      row.appendChild(
        node(
          "span",
          null,
          ` ${token.chain_display} · ${token.address}${token.note ? " · " + token.note : ""}`
        )
      );
      protectedList.appendChild(row);
    });
    if (!protectedList.childElementCount) {
      protectedList.textContent = "The list is empty on this instance.";
    }
  } catch (error) {
    protectedList.textContent = "The protected list could not be loaded.";
  }
}

function errorMessage(data, status) {
  if (data && data.detail) {
    if (typeof data.detail === "string") return data.detail;
    if (data.detail.message) return data.detail.message;
    if (Array.isArray(data.detail)) return "That value cannot be looked up. Check the address.";
  }
  return `The check failed (HTTP ${status}).`;
}

function clearResult() {
  result.replaceChildren();
  result.hidden = true;
}

function showError(message) {
  clearResult();
  const box = node("div", "check-error");
  box.appendChild(node("p", null, message));
  box.appendChild(
    node(
      "p",
      null,
      "Nothing is cached from a failed lookup, so trying the same address again runs the check again."
    )
  );
  result.appendChild(box);
  result.hidden = false;
}

function section(title) {
  const wrapper = node("section");
  wrapper.appendChild(node("h2", "section-title", title));
  return wrapper;
}

function renderVerdict(payload) {
  const block = node("section", "verdict");
  block.dataset.verdict = payload.verdict;
  block.appendChild(node("div", "verdict-label", payload.label));
  block.appendChild(node("h3", null, payload.headline));
  block.appendChild(node("p", null, payload.reason));
  return block;
}

function fact(label, value, href) {
  const cell = node("div", "fact");
  cell.appendChild(node("span", null, label));
  if (href) {
    const link = node("a", null, value);
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    cell.appendChild(link);
  } else {
    cell.appendChild(node("strong", null, value));
  }
  return cell;
}

function renderFacts(payload) {
  const token = payload.token || {};
  const deployer = payload.deployer;
  const grid = node("div", "facts");
  grid.appendChild(fact("Chain", payload.chain_display || payload.chain));
  grid.appendChild(fact("Contract", payload.address, payload.explorer_url || null));
  grid.appendChild(fact("Symbol reported", token.symbol || "not reported"));
  grid.appendChild(fact("Name reported", token.name || "not reported"));
  grid.appendChild(
    fact("Decimals", token.decimals === null || token.decimals === undefined ? "not reported" : token.decimals)
  );
  if (token.total_supply) grid.appendChild(fact("Total supply", token.total_supply));
  if (deployer && deployer.address) {
    grid.appendChild(fact(`Deployer (${deployer.source || "explorer"})`, deployer.address));
  } else {
    grid.appendChild(fact("Deployer", "not retrieved"));
  }
  grid.appendChild(
    fact("Checked", `${payload.checked_at}${payload.cached ? " · cached" : ""}`)
  );
  return grid;
}

function renderCharacters(payload) {
  const characters = payload.characters || [];
  if (!characters.length) return null;
  const wrapper = section("The ticker, character by character");
  const table = node("table", "chars");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["Character", "Codepoint", "Unicode name", "Script", "Reads as"].forEach((label) => {
    headRow.appendChild(node("th", null, label));
  });
  head.appendChild(headRow);
  table.appendChild(head);
  const body = document.createElement("tbody");
  characters.forEach((entry) => {
    const row = document.createElement("tr");
    const glyph = node("td", entry.invisible ? "glyph invisible" : "glyph", entry.invisible ? "nothing" : entry.char);
    row.appendChild(glyph);
    row.appendChild(node("td", null, entry.codepoint));
    row.appendChild(node("td", null, entry.name));
    row.appendChild(node("td", null, entry.script));
    let reads = "itself";
    if (entry.invisible) reads = "nothing";
    else if (entry.looks_like) reads = entry.looks_like;
    row.appendChild(node("td", null, reads));
    body.appendChild(row);
  });
  table.appendChild(body);
  wrapper.appendChild(table);
  return wrapper;
}

function renderEvidence(payload) {
  const evidence = payload.evidence || [];
  if (!evidence.length) return null;
  const wrapper = section("How that was decided");
  const list = node("ul", "evidence");
  evidence.forEach((item) => {
    const entry = node("li");
    entry.appendChild(node("b", null, item.label));
    entry.appendChild(node("span", null, item.detail));
    if (item.url) {
      const link = node("a", null, "Open on the explorer");
      link.href = item.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      entry.appendChild(link);
    }
    list.appendChild(entry);
  });
  wrapper.appendChild(list);
  return wrapper;
}

function renderNotes(payload) {
  const notes = payload.notes || [];
  if (!notes.length) return null;
  const wrapper = section("Also worth knowing");
  const list = node("ul", "note-list");
  notes.forEach((note) => list.appendChild(node("li", null, note)));
  wrapper.appendChild(list);
  return wrapper;
}

function renderSources(payload) {
  const sources = payload.sources || [];
  if (!sources.length) return null;
  const wrapper = section("Where this came from");
  const list = node("ul", "note-list");
  sources.forEach((source) => {
    const item = node("li");
    item.appendChild(node("span", null, `${source.label}: ${source.detail}`));
    list.appendChild(item);
  });
  wrapper.appendChild(list);
  return wrapper;
}

function render(payload) {
  clearResult();
  result.appendChild(renderVerdict(payload));
  result.appendChild(renderFacts(payload));
  [renderCharacters(payload), renderEvidence(payload), renderNotes(payload), renderSources(payload)]
    .filter(Boolean)
    .forEach((block) => result.appendChild(block));
  result.hidden = false;
}

async function runCheck(chain, address) {
  if (!address) {
    showError("Paste a token contract address first.");
    return;
  }
  setBusy(true);
  try {
    const query = new URLSearchParams({ chain: chain, address: address });
    const response = await fetch(`/api/token-check?${query.toString()}`);
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      showError(errorMessage(data, response.status));
      return;
    }
    render(data);
  } catch (error) {
    showError(`Could not reach the check. ${error && error.message ? error.message : ""}`.trim());
  } finally {
    setBusy(false);
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  runCheck(chainSelect.value || "ethereum", addressInput.value.trim());
});

document.querySelectorAll(".check-examples button").forEach((example) => {
  example.addEventListener("click", () => {
    chainSelect.value = example.dataset.chain;
    addressInput.value = example.dataset.address;
    runCheck(example.dataset.chain, example.dataset.address);
  });
});

loadChains();
loadProtectedList();
