/* M5-S3 shadow reviewer page.
 *
 *  - every node is built with createElement/textContent: no innerHTML, no inline script
 *    or style (the CSP forbids both), so a record's text can only ever be shown as text;
 *  - nothing here polls: a record list is fetched only when the reviewer asks for it;
 *  - the server decides which bases a verdict may claim and who the reviewer is: the page
 *    sends only {day, digest, verdict, basis}, never a name or a mailbox;
 *  - an error is shown as a fixed sentence chosen by HTTP status, never the server's words.
 */
(function () {
  "use strict";

  var VERDICTS = [
    ["regex_correct", "Regex was right"],
    ["candidate_correct", "AI was right"],
    ["both_wrong", "Both wrong"],
    ["unclear", "Unclear"],
  ];
  var BASIS_LABELS = {
    telemetry_only: "Judged from the labels only",
    original_message: "Read the original message in the desk",
    persisted_evidence: "Read the stored evidence",
  };
  var SENTENCES = {
    400: "That request was not valid.",
    403: "You may not do that here.",
    404: "That record is no longer available.",
    429: "Too many requests. Wait a minute and try again.",
    503: "Records are unavailable right now. Try again shortly.",
  };

  var state = { day: "", cursor: null, loading: false };

  function $(id) { return document.getElementById(id); }
  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function setStatus(text) { $("sr-status").textContent = text || ""; }
  function sentence(status) {
    return SENTENCES[status] || "Something went wrong. Try again.";
  }
  function clock(iso) { return iso ? String(iso).slice(11, 19) : ""; }

  function api(method, url, body) {
    var init = { method: method, credentials: "same-origin", headers: {} };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    return fetch(url, init).then(function (response) {
      if (response.status === 401) {
        window.location.assign("/login");
        return { status: 401, data: null };
      }
      return response.json().then(
        function (data) { return { status: response.status, data: data }; },
        function () { return { status: response.status, data: null }; }
      );
    });
  }

  function banner(config) {
    var box = $("sr-banner");
    var text = "";
    if (config && !config.shadow_enabled) {
      text = "Shadow classification is off. Records kept from earlier are shown until they expire.";
    } else if (config && !config.mailbox_shadowed) {
      text = "Shadow classification is not running for your mailbox.";
    }
    box.textContent = text;
    box.hidden = !text;
    $("sr-summary-all").hidden = !(config && config.is_admin);
  }

  function evidenceCell(row) {
    var cell = el("td");
    if (row.evidence_state !== "persisted") {
      cell.appendChild(el("span", "Not stored", "sr-muted"));
      return cell;
    }
    cell.appendChild(el("span", "Stored"));
    if (row.reason) cell.appendChild(el("div", row.reason));
    if (row.evidence && row.evidence.length) {
      var list = el("ul", null, "sr-evidence");
      row.evidence.forEach(function (item) {
        list.appendChild(el("li", (item.kind ? item.kind + ": " : "") + (item.span || "")));
      });
      cell.appendChild(list);
    }
    return cell;
  }

  function verdictCell(row) {
    var cell = el("td");
    if (row.my_verdict) {
      cell.appendChild(el("span", "You: " + labelOf(row.my_verdict.verdict)));
      cell.appendChild(el("div", BASIS_LABELS[row.my_verdict.basis] || "", "sr-muted"));
      return cell;
    }
    var holder = el("div", null, "sr-verdicts");
    var basis = el("select");
    (row.bases || ["telemetry_only"]).forEach(function (name) {
      var option = el("option", BASIS_LABELS[name] || name);
      option.value = name;
      basis.appendChild(option);
    });
    holder.appendChild(basis);
    VERDICTS.forEach(function (pair) {
      var button = el("button", pair[1]);
      button.type = "button";
      button.addEventListener("click", function () { submit(row, pair[0], basis.value, cell); });
      holder.appendChild(button);
    });
    cell.appendChild(holder);
    if (row.request_id) {
      cell.appendChild(el("div", "Held in your desk as " + row.request_id, "sr-muted"));
    }
    return cell;
  }

  function labelOf(verdict) {
    for (var i = 0; i < VERDICTS.length; i += 1) {
      if (VERDICTS[i][0] === verdict) return VERDICTS[i][1];
    }
    return "";
  }

  function rowEl(row) {
    var tr = el("tr");
    tr.appendChild(el("td", clock(row.at)));
    tr.appendChild(el("td", row.regex_intent));
    var candidate = el("td");
    candidate.appendChild(el("span", row.candidate_kind || "no decision"));
    if (row.candidate_rule) candidate.appendChild(el("span", " (" + row.candidate_rule + ")", "sr-muted"));
    if (row.disagrees) candidate.appendChild(el("div", "Disagrees with regex", "sr-disagree"));
    tr.appendChild(candidate);
    var result = el("td", row.model_outcome);
    if (row.failure) result.appendChild(el("div", "Failure: " + row.failure, "sr-muted"));
    tr.appendChild(result);
    tr.appendChild(el("td", row.model_calls ? row.latency_ms + " ms" : "-"));
    tr.appendChild(el("td", row.model_calls
      ? row.model_calls + " call, " + row.prompt_tokens + " in / " + row.completion_tokens + " out"
      : "no call"));
    tr.appendChild(evidenceCell(row));
    tr.appendChild(verdictCell(row));
    return tr;
  }

  function render(data, append) {
    var body = $("sr-rows");
    if (!append) {
      while (body.firstChild) body.removeChild(body.firstChild);
    }
    (data.rows || []).forEach(function (row) { body.appendChild(rowEl(row)); });
    var any = body.firstChild !== null && body.firstChild !== undefined;
    $("sr-table").hidden = !any;
    $("sr-empty").hidden = any;
    $("sr-more").hidden = !data.next_cursor;
    state.cursor = data.next_cursor || null;
    state.day = data.day || state.day;
    $("sr-day").value = state.day;
    banner(data.config);
  }

  function load(append) {
    if (state.loading) return Promise.resolve();
    state.loading = true;
    var day = $("sr-day").value || "";
    var query = [];
    if (day) query.push("day=" + encodeURIComponent(day));
    if (append && state.cursor) query.push("cursor=" + encodeURIComponent(state.cursor));
    setStatus("Loading...");
    return api("GET", "/api/live/shadow/records" + (query.length ? "?" + query.join("&") : ""))
      .then(function (result) {
        state.loading = false;
        if (result.status !== 200 || !result.data) {
          setStatus(result.status === 401 ? "" : sentence(result.status));
          return;
        }
        render(result.data, append);
        setStatus("");
      }, function () {
        state.loading = false;
        setStatus(sentence(0));
      });
  }

  function submit(row, verdict, basis, cell) {
    setStatus("Saving...");
    return api("POST", "/api/live/shadow/verdict", {
      day: state.day, digest: row.digest, verdict: verdict, basis: basis,
    }).then(function (result) {
      if (result.status === 201 || result.status === 200) {
        row.my_verdict = { verdict: verdict, basis: basis };
        var fresh = verdictCell(row);
        while (cell.firstChild) cell.removeChild(cell.firstChild);
        while (fresh.firstChild) cell.appendChild(fresh.firstChild);
        setStatus(result.status === 201 ? "Saved." : "You had already judged this one.");
      } else {
        setStatus(result.status === 401 ? "" : sentence(result.status));
      }
    }, function () { setStatus(sentence(0)); });
  }

  function summaryRows(summary) {
    var dl = el("dl");
    function add(name, value) { dl.appendChild(el("dt", name)); dl.appendChild(el("dd", value)); }
    add("Records read", summary.records + (summary.truncated ? " (more exist)" : ""));
    add("Agree with regex", summary.agree);
    add("Disagree with regex", summary.disagree);
    add("No definite candidate", summary.no_definite_candidate);
    add("Model calls", summary.model_calls);
    add("Tokens in / out", summary.prompt_tokens + " / " + summary.completion_tokens);
    add("Latency p50 / p95", summary.latency_ms.p50 + " / " + summary.latency_ms.p95 + " ms");
    Object.keys(summary.by_outcome || {}).forEach(function (k) { add("Outcome: " + k, summary.by_outcome[k]); });
    Object.keys(summary.by_failure || {}).forEach(function (k) { add("Failure: " + k, summary.by_failure[k]); });
    return dl;
  }

  function showSummary(scope) {
    var day = $("sr-day").value || "";
    var query = "?scope=" + scope + (day ? "&day=" + encodeURIComponent(day) : "");
    setStatus("Loading...");
    return api("GET", "/api/live/shadow/summary" + query).then(function (result) {
      var box = $("sr-summary-box");
      if (result.status !== 200 || !result.data) {
        setStatus(result.status === 401 ? "" : sentence(result.status));
        return;
      }
      while (box.firstChild) box.removeChild(box.firstChild);
      if (result.data.mailboxes) {
        result.data.mailboxes.forEach(function (entry) {
          box.appendChild(el("h2", entry.mailbox));
          box.appendChild(entry.summary ? summaryRows(entry.summary) : el("p", "Unavailable.", "sr-muted"));
        });
      } else {
        box.appendChild(summaryRows(result.data.summary));
      }
      box.hidden = false;
      banner(result.data.config);
      setStatus("");
    }, function () { setStatus(sentence(0)); });
  }

  $("sr-load").addEventListener("click", function () { load(false); });
  $("sr-more").addEventListener("click", function () { load(true); });
  $("sr-summary").addEventListener("click", function () { showSummary("own"); });
  $("sr-summary-all").addEventListener("click", function () { showSummary("all"); });
  $("sr-day").addEventListener("keydown", function (event) {
    if (event.key === "Enter") load(false);
  });
  window.__shadowReview = { rowEl: rowEl, render: render, load: load, submit: submit, state: state };
  load(false);
})();
