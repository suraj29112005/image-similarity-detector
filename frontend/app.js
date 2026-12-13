let files = [];
let previewUrls = [];
let sessionId = null;
let reportData = null;
let activeTab = "all";
let searchTerm = "";
let compareMode = "side";
let lastCompare = null;

const el = (id) => document.getElementById(id);

function esc(str) {
  return String(str).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtBytes(b) {
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

let toastTimer = null;
function showToast(msg) {
  const t = el("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 2800);
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  el("theme-toggle").textContent = theme === "dark" ? "☀️" : "🌙";
  localStorage.setItem("simimg_theme", theme);
}
applyTheme(localStorage.getItem("simimg_theme") || "light");
el("theme-toggle").onclick = () => applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");

function renderUploadPreviews() {
  previewUrls.forEach((u) => URL.revokeObjectURL(u));
  previewUrls = [];
  const grid = el("upload-preview-grid");
  if (!files.length) {
    grid.hidden = true;
    grid.innerHTML = "";
    return;
  }
  grid.hidden = false;
  grid.innerHTML = files
    .map((f, idx) => {
      const url = URL.createObjectURL(f);
      previewUrls.push(url);
      return `
        <div class="preview-item">
          <button type="button" class="preview-remove" onclick="removeSelectedFile(${idx})" title="Remove">✕</button>
          <img src="${url}" alt="${esc(f.name)}" />
          <div class="preview-name" title="${esc(f.name)}">${esc(f.name)}</div>
          <div class="muted">${fmtBytes(f.size)}</div>
        </div>
      `;
    })
    .join("");
}

window.removeSelectedFile = (idx) => {
  files.splice(idx, 1);
  el("file-count").textContent = `${files.length} image${files.length === 1 ? "" : "s"} selected`;
  el("analyze-btn").disabled = files.length === 0;
  renderUploadPreviews();
};

function setFiles(list) {
  const allowed = /\.(jpe?g|png|webp)$/i;
  files = Array.from(list || []).filter((f) => allowed.test(f.name));
  el("file-count").textContent = `${files.length} image${files.length === 1 ? "" : "s"} selected`;
  el("analyze-btn").disabled = files.length === 0;
  renderUploadPreviews();
}

function setThreshold(val) {
  const v = Math.max(50, Math.min(100, Number(val) || 90));
  el("threshold").value = String(v);
  el("threshold-val").textContent = `${v}%`;
  document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", Number(c.dataset.val) === v));
}

el("browse-btn").onclick = (e) => { e.stopPropagation(); el("file-input").click(); };
el("folder-btn").onclick = (e) => { e.stopPropagation(); el("folder-input").click(); };
el("drop-zone").onclick = () => el("file-input").click();
el("file-input").onchange = () => setFiles(el("file-input").files);
el("folder-input").onchange = () => setFiles(el("folder-input").files);
["dragenter", "dragover"].forEach((ev) => el("drop-zone").addEventListener(ev, (e) => { e.preventDefault(); el("drop-zone").classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => el("drop-zone").addEventListener(ev, (e) => { e.preventDefault(); el("drop-zone").classList.remove("over"); }));
el("drop-zone").addEventListener("drop", (e) => setFiles(e.dataTransfer.files));

el("threshold").oninput = () => setThreshold(el("threshold").value);
document.querySelectorAll(".chip").forEach((c) => (c.onclick = () => setThreshold(c.dataset.val)));

document.querySelectorAll(".tab").forEach((tab) => {
  tab.onclick = () => {
    activeTab = tab.dataset.tab;
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    if (reportData) renderGroups(reportData);
  };
});

el("search-input").oninput = (e) => {
  searchTerm = e.target.value.trim().toLowerCase();
  if (reportData) renderGroups(reportData);
};

document.querySelectorAll(".mode-btn").forEach((btn) => {
  btn.onclick = () => {
    compareMode = btn.dataset.mode;
    document.querySelectorAll(".mode-btn").forEach((b) => b.classList.toggle("active", b === btn));
    if (lastCompare) renderCompareOutput(lastCompare);
  };
});

el("upload-form").onsubmit = (e) => {
  e.preventDefault();
  if (!files.length) return;
  el("error-box").hidden = true;
  el("progress-wrap").hidden = false;
  el("progress-bar").style.width = "0%";
  el("status-text").textContent = "Uploading & hashing images...";

  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  fd.append("threshold", el("threshold").value);
  fd.append("detect_rotations", String(el("opt-rotations").checked));
  fd.append("enable_orb", String(el("opt-orb").checked));

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/analyze");
  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) el("progress-bar").style.width = `${Math.round((ev.loaded / ev.total) * 100)}%`;
  };
  xhr.onload = () => {
    el("progress-bar").style.width = "100%";
    if (xhr.status >= 200 && xhr.status < 300) {
      el("status-text").textContent = "Analysis complete.";
      reportData = JSON.parse(xhr.responseText);
      sessionId = reportData.session_id;
      render(reportData);
      el("rethreshold-btn").hidden = false;
      el("export-bar").hidden = false;
      showToast(`Analyzed ${reportData.summary.total_images} images.`);
    } else {
      el("error-box").textContent = xhr.responseText || "Upload failed.";
      el("error-box").hidden = false;
    }
  };
  xhr.send(fd);
};

el("rethreshold-btn").onclick = async () => {
  if (!sessionId) return;
  const fd = new FormData();
  fd.append("session_id", sessionId);
  fd.append("threshold", el("threshold").value);
  fd.append("detect_rotations", String(el("opt-rotations").checked));
  fd.append("enable_orb", String(el("opt-orb").checked));
  const res = await fetch("/api/rethreshold", { method: "POST", body: fd });
  reportData = await res.json();
  render(reportData);
  showToast(`Updated threshold to ${el("threshold").value}%.`);
};

function getRedundantDuplicateIds(data) {
  const removable = new Map();
  [...data.exact_groups, ...data.near_duplicate_groups, ...data.similar_groups].forEach((g) => {
    g.images.forEach((img) => {
      if (img.image_id !== g.recommended_keep_id) {
        removable.set(img.image_id, img.size_bytes);
      }
    });
  });
  return removable;
}

async function bulkDelete(ids, label) {
  if (!sessionId || !ids.length) return;
  const res = await fetch(`/api/sessions/${sessionId}/bulk-delete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ image_ids: ids }),
  });
  if (res.ok) {
    reportData = await res.json();
    render(reportData);
    showToast(label || `Deleted ${ids.length} duplicate image(s).`);
  }
}

el("btn-autoclean").onclick = () => {
  if (!reportData) return;
  const removable = getRedundantDuplicateIds(reportData);
  if (!removable.size) return;
  if (confirm(`Delete ${removable.size} redundant duplicate image(s) and keep the sharpest/highest-res copy of every group?`)) {
    bulkDelete(Array.from(removable.keys()), `Auto-cleaned ${removable.size} duplicate(s)!`);
  }
};

window.deleteImage = async (imageId) => {
  if (!sessionId) return;
  const res = await fetch(`/api/sessions/${sessionId}/images/${imageId}`, { method: "DELETE" });
  if (res.ok) {
    reportData = await res.json();
    render(reportData);
    showToast("Image removed from session.");
  }
};

window.cleanGroup = (groupId) => {
  if (!reportData) return;
  const allGroups = [...reportData.exact_groups, ...reportData.near_duplicate_groups, ...reportData.similar_groups];
  const grp = allGroups.find((g) => g.group_id === groupId);
  if (!grp) return;
  const ids = grp.images.filter((i) => i.image_id !== grp.recommended_keep_id).map((i) => i.image_id);
  bulkDelete(ids, `Cleaned ${ids.length} duplicate(s) from ${grp.label}.`);
};

window.downloadContactSheet = (groupId) => {
  if (!sessionId) return;
  window.location.href = `/api/contact-sheet?session_id=${encodeURIComponent(sessionId)}&group_id=${encodeURIComponent(groupId)}`;
};

window.quickCompare = (idA, idB) => {
  el("sel-a").value = idA;
  el("sel-b").value = idB;
  el("compare").scrollIntoView({ behavior: "smooth" });
  runCompare();
};

window.openLightbox = (imageId) => {
  const img = reportData?.all_images.find((i) => i.image_id === imageId);
  if (!img) return;
  el("lightbox-img").src = img.url;
  const exifBits = [];
  if (img.exif?.camera_model) exifBits.push(`<span>Camera: <strong>${esc(img.exif.camera_model)}</strong></span>`);
  if (img.exif?.date_taken) exifBits.push(`<span>Taken: ${esc(img.exif.date_taken)}</span>`);
  el("lightbox-meta").innerHTML = `
    <strong>${esc(img.filename)}</strong>
    <span>${img.resolution} • ${fmtBytes(img.size_bytes)} • ${img.format} (${img.color_mode})</span>
    <span>Sharpness: <strong>${img.sharpness_score}</strong> ${img.is_blurry ? "(Blurry)" : "(Sharp)"}</span>
    ${exifBits.join("")}
    <span>pHash: <code>${img.phash}</code></span>
    <span>SHA-256: <code>${img.sha256.slice(0, 18)}...</code></span>
  `;
  el("lightbox").hidden = false;
};

el("lightbox-close").onclick = () => (el("lightbox").hidden = true);
el("lightbox").onclick = (e) => { if (e.target === el("lightbox")) el("lightbox").hidden = true; };
document.addEventListener("keydown", (e) => { if (e.key === "Escape") el("lightbox").hidden = true; });

function thumbHtml(img, keepId, allowDelete) {
  const isKeep = keepId && img.image_id === keepId;
  return `
    <div class="thumb">
      <img src="${img.url}" alt="${esc(img.filename)}" loading="lazy" onclick="openLightbox('${img.image_id}')" />
      <div class="thumb-title">${esc(img.filename)}</div>
      <div class="muted">${img.resolution} • ${fmtBytes(img.size_bytes)} • Sharp: ${img.sharpness_score}</div>
      <div class="badge-row">
        ${isKeep ? '<span class="badge keep">★ Recommended Keep</span>' : ""}
        ${img.is_blurry ? '<span class="badge blur">Blurry</span>' : ""}
      </div>
      ${allowDelete && !isKeep ? `<div><button class="btn danger" onclick="deleteImage('${img.image_id}')">Delete</button></div>` : ""}
    </div>
  `;
}

function renderGroups(data) {
  let html = "";
  const matchesSearch = (img) => !searchTerm || img.filename.toLowerCase().includes(searchTerm);

  if (activeTab === "uploaded") {
    const all = data.all_images.filter(matchesSearch);
    el("groups-content").innerHTML = `<h3>All Uploaded Photos (${all.length})</h3>` +
      (all.length
        ? `<div class="thumb-grid">${all.map((i) => thumbHtml(i, null, false)).join("")}</div>`
        : `<p class="muted">No matching uploaded photos.</p>`);
    return;
  }

  const sections = [
    ["exact", "Exact Duplicate Groups", data.exact_groups, "exact"],
    ["near", "Near-Duplicate Groups", data.near_duplicate_groups, "near"],
    ["similar", "Similar Image Groups", data.similar_groups, "near"],
  ];

  sections.forEach(([key, title, list, cls]) => {
    if (activeTab !== "all" && activeTab !== key) return;
    const filtered = list.filter((g) => g.images.some(matchesSearch));
    html += `<h3>${title} (${filtered.length})</h3>`;
    if (!filtered.length) html += `<p class="muted">None found.</p>`;
    filtered.forEach((g) => {
      const methods = g.methods?.length ? ` • ${g.methods.join("+")}` : "";
      const canCompare = g.images.length >= 2;
      html += `
        <div class="group-box">
          <div class="group-head">
            <strong>${esc(g.label)}${methods}</strong>
            <div class="actions">
              <span class="badge ${cls}">Similarity: ${g.similarity}%</span>
              ${canCompare ? `<button class="btn secondary" onclick="quickCompare('${g.images[0].image_id}','${g.images[1].image_id}')">Compare Top 2</button>` : ""}
              <button class="btn secondary" onclick="downloadContactSheet('${g.group_id}')">Contact Sheet</button>
              <button class="btn danger" style="margin-top:0" onclick="cleanGroup('${g.group_id}')">Clean Group</button>
            </div>
          </div>
          <div class="thumb-grid">${g.images.filter(matchesSearch).map((i) => thumbHtml(i, g.recommended_keep_id, true)).join("")}</div>
        </div>
      `;
    });
  });

  if (activeTab === "all" || activeTab === "unique") {
    const uniq = data.unique_images.filter(matchesSearch);
    html += `<h3>Unique Images (${uniq.length})</h3>`;
    html += uniq.length
      ? `<div class="thumb-grid">${uniq.map((i) => thumbHtml(i, null, false)).join("")}</div>`
      : `<p class="muted">No matching unique images.</p>`;
  }

  el("groups-content").innerHTML = html;
}

function render(data) {
  window.render = render;
  const s = data.summary;
  const removable = getRedundantDuplicateIds(data);
  let reclaimBytes = 0;
  removable.forEach((bytes) => (reclaimBytes += bytes));

  el("dashboard").hidden = false;
  el("btn-autoclean").hidden = removable.size === 0;
  el("reclaim-badge").hidden = reclaimBytes === 0;
  el("reclaim-badge").textContent = `Reclaimable Space: ${fmtBytes(reclaimBytes)} (${removable.size} files)`;

  el("stats-grid").innerHTML = `
    <div class="stat" style="--accent:#2563eb"><strong>${s.total_images}</strong><span>Total Analyzed</span></div>
    <div class="stat" style="--accent:#dc2626"><strong>${s.exact_duplicates}</strong><span>Exact Duplicates</span></div>
    <div class="stat" style="--accent:#d97706"><strong>${s.near_duplicates}</strong><span>Near Duplicates</span></div>
    <div class="stat" style="--accent:#7c3aed"><strong>${s.similar_images}</strong><span>Similar Images</span></div>
    <div class="stat" style="--accent:#059669"><strong>${s.unique_images}</strong><span>Unique Images</span></div>
  `;

  if (data.rejected_files.length) {
    el("rejected-list").hidden = false;
    el("rejected-list").innerHTML = `<strong>Skipped (${data.rejected_files.length}):</strong> ` +
      data.rejected_files.map((r) => `${esc(r.filename)} (${esc(r.reason)})`).join("; ");
  } else {
    el("rejected-list").hidden = true;
  }

  el("groups").hidden = false;
  renderGroups(data);

  if (data.all_images.length >= 2) {
    el("compare").hidden = false;
    const opts = data.all_images.map((i) => `<option value="${i.image_id}">${esc(i.filename)} (${i.resolution})</option>`).join("");
    el("sel-a").innerHTML = opts;
    el("sel-b").innerHTML = opts;
    el("sel-b").selectedIndex = 1;
  } else {
    el("compare").hidden = true;
  }
}

async function runCompare() {
  const aId = el("sel-a").value;
  const bId = el("sel-b").value;
  const res = await fetch(`/api/compare?session_id=${sessionId}&image_a_id=${aId}&image_b_id=${bId}`);
  const cmp = await res.json();
  const imgA = reportData.all_images.find((i) => i.image_id === aId);
  const imgB = reportData.all_images.find((i) => i.image_id === bId);
  lastCompare = { cmp, imgA, imgB };
  renderCompareOutput(lastCompare);
}

function renderCompareOutput({ cmp, imgA, imgB }) {
  const banner = `
    <div class="compare-banner">
      <span><strong>pHash:</strong> ${cmp.phash_similarity}% (dist ${cmp.phash_hamming_distance}/64, rot ${cmp.matched_rotation}°)</span>
      <span><strong>dHash:</strong> ${cmp.dhash_similarity}%</span>
      <span><strong>ORB:</strong> ${cmp.orb_similarity}%</span>
      <span class="badge keep">★ Keep: ${esc(cmp.recommended_keep_filename)}</span>
    </div>
  `;

  if (compareMode === "heatmap") {
    const heatUrl = `/api/diff-heatmap?session_id=${encodeURIComponent(sessionId)}&image_a_id=${encodeURIComponent(imgA.image_id)}&image_b_id=${encodeURIComponent(imgB.image_id)}`;
    el("compare-output").innerHTML = `
      ${banner}
      <div class="heatmap-wrap">
        <img src="${heatUrl}" alt="Pixel difference heatmap" />
        <p class="muted" style="margin:0.6rem 0 0;font-size:0.82rem;">Bright orange/yellow areas highlight pixel-level changes (edits, watermarks, crops, or compression).</p>
      </div>
    `;
  } else if (compareMode === "slider") {
    el("compare-output").innerHTML = `
      ${banner}
      <div class="split-wrap">
        <img src="${imgB.url}" alt="${esc(imgB.filename)}" />
        <div id="split-top" class="split-top" style="width:50%">
          <img src="${imgA.url}" alt="${esc(imgA.filename)}" />
        </div>
        <input id="split-range" class="split-slider" type="range" min="0" max="100" value="50" />
      </div>
      <div class="split-labels">
        <span>◀ Left: <strong>${esc(imgA.filename)}</strong> (${imgA.resolution})</span>
        <span>Right: <strong>${esc(imgB.filename)}</strong> (${imgB.resolution}) ▶</span>
      </div>
    `;
    el("split-range").oninput = (e) => {
      el("split-top").style.width = `${e.target.value}%`;
    };
  } else {
    el("compare-output").innerHTML = `
      ${banner}
      <div class="compare-grid">
        <div class="compare-pane">
          <img src="${imgA.url}" alt="${esc(imgA.filename)}" />
          <div class="thumb-title">${esc(imgA.filename)}</div>
          <div class="muted">${imgA.resolution} • ${fmtBytes(imgA.size_bytes)} • Sharp: ${imgA.sharpness_score}</div>
        </div>
        <div class="compare-pane">
          <img src="${imgB.url}" alt="${esc(imgB.filename)}" />
          <div class="thumb-title">${esc(imgB.filename)}</div>
          <div class="muted">${imgB.resolution} • ${fmtBytes(imgB.size_bytes)} • Sharp: ${imgB.sharpness_score}</div>
        </div>
      </div>
    `;
  }
}

el("compare-btn").onclick = runCompare;
el("btn-zip").onclick = () => (window.location.href = `/api/download-clean-zip?session_id=${encodeURIComponent(sessionId)}`);
el("btn-json").onclick = () => (window.location.href = `/api/export?session_id=${sessionId}&fmt=json`);
el("btn-csv").onclick = () => (window.location.href = `/api/export?session_id=${sessionId}&fmt=csv`);
const historyBtn = document.getElementById("historyBtn");
const historyPanel = document.getElementById("historyPanel");
const historyStatus = document.getElementById("historyStatus");
const historyList = document.getElementById("historyList");

async function loadCloudinaryHistory() {
  if (!historyPanel || !historyStatus || !historyList) return;
  historyPanel.style.display = "block";
  historyStatus.textContent = "Loading saved history from Cloudinary...";
  historyList.innerHTML = "";

  try {
    const res = await fetch("/api/history?max_results=100");
    const data = await res.json();

    if (!res.ok) {
      historyStatus.textContent = data.detail || "Failed to load history.";
      return;
    }

    if (!data.cloudinary_enabled) {
      historyStatus.textContent = "Cloudinary is not enabled on this server.";
      return;
    }

    if (data.error) {
      historyStatus.textContent = `Cloudinary error: ${data.error}`;
      return;
    }

    if (!data.sessions || data.sessions.length === 0) {
      historyStatus.textContent = "No saved images found in Cloudinary (simimg_studio).";
      return;
    }

    historyStatus.textContent = `Total saved images: ${data.total_images} across ${data.sessions.length} session(s).`;

    data.sessions.forEach((sess) => {
      const card = document.createElement("div");
      card.className = "history-session-card";
      card.style.border = "1px solid #444";
      card.style.padding = "10px";
      card.style.marginBottom = "12px";
      card.style.borderRadius = "8px";

      const title = document.createElement("div");
      title.innerHTML = `<strong>Session:</strong> ${sess.session_id} (${sess.image_count} image(s))`;
      title.style.marginBottom = "8px";
      card.appendChild(title);

      const grid = document.createElement("div");
      grid.style.display = "flex";
      grid.style.flexWrap = "wrap";
      grid.style.gap = "8px";

      sess.images.forEach((img) => {
        const thumbWrap = document.createElement("a");
        thumbWrap.href = img.cloud_url;
        thumbWrap.target = "_blank";
        thumbWrap.rel = "noopener noreferrer";
        thumbWrap.title = `${img.filename} (${img.width || "?"}x${img.height || "?"})`;

        const thumb = document.createElement("img");
        thumb.src = img.cloud_url;
        thumb.alt = img.filename;
        thumb.style.width = "84px";
        thumb.style.height = "84px";
        thumb.style.objectFit = "cover";
        thumb.style.borderRadius = "6px";

        thumbWrap.appendChild(thumb);
        grid.appendChild(thumbWrap);
      });

      card.appendChild(grid);
      historyList.appendChild(card);
    });
  } catch (err) {
    historyStatus.textContent = `Network error: ${err.message}`;
  }
}

if (historyBtn) {
  historyBtn.addEventListener("click", loadCloudinaryHistory);
}
(function initPastHistory() {
  const btn = document.getElementById("loadHistoryBtn");
  const msg = document.getElementById("pastHistoryMsg");
  const grid = document.getElementById("pastHistoryGrid");
  if (!btn || !msg || !grid) return;

  btn.addEventListener("click", async () => {
    msg.textContent = "Loading past history...";
    grid.innerHTML = "";

    try {
      const resp = await fetch("/api/history?max_results=100");
      const data = await resp.json();

      if (!resp.ok) {
        msg.textContent = data.detail || "Failed to load history.";
        return;
      }

      if (data.sync_error) {
        msg.textContent = "Cloudinary sync warning: " + data.sync_error;
      }

      if (!data.sessions || data.sessions.length === 0) {
        msg.textContent = "Koi purani history nahi mili.";
        return;
      }

      msg.textContent =
        "Total images: " +
        data.total_images +
        " across " +
        data.sessions.length +
        " session(s).";

      data.sessions.forEach((sess) => {
        const card = document.createElement("div");
        card.style.border = "1px solid #555";
        card.style.borderRadius = "8px";
        card.style.padding = "10px";
        card.style.marginBottom = "12px";

        const title = document.createElement("div");
        title.textContent =
          "Session: " + sess.session_id + " (" + sess.image_count + " images)";
        title.style.fontWeight = "600";
        title.style.marginBottom = "8px";
        card.appendChild(title);

        const loadBtn = document.createElement("button");
        loadBtn.type = "button";
        loadBtn.textContent = "Load Analysis";
        loadBtn.style.marginBottom = "8px";
        loadBtn.style.marginRight = "8px";
        loadBtn.addEventListener("click", () => {
          const savedAnalysis = sess.extra && sess.extra.analysis;
          if (!savedAnalysis) {
            msg.textContent = "Is session ka saved analysis nahi mila (naya upload/analyze karein).";
            return;
          }
          const renderFn = typeof render === "function" ? render : window.render;
          if (typeof renderFn === "function") {
            renderFn(savedAnalysis);
            msg.textContent = "Loaded saved analysis for session: " + sess.session_id;
          } else {
            msg.textContent = "Render function nahi mila.";
          }
        });
        card.appendChild(loadBtn);

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.textContent = "Delete";
        delBtn.style.marginBottom = "8px";
        delBtn.addEventListener("click", async () => {
          delBtn.disabled = true;
          try {
            const resp = await fetch(`/api/history/${encodeURIComponent(sess.session_id)}`, {
              method: "DELETE",
            });
            if (!resp.ok) {
              throw new Error("Delete failed");
            }
            card.remove();
            msg.textContent = "Deleted session from history: " + sess.session_id;
          } catch (err) {
            delBtn.disabled = false;
            msg.textContent = "History delete nahi ho paya.";
          }
        });
        card.appendChild(delBtn);

        const row = document.createElement("div");
        row.style.display = "flex";
        row.style.flexWrap = "wrap";
        row.style.gap = "8px";

        (sess.images || []).forEach((img) => {
          if (!img.cloud_url) return;
          const link = document.createElement("a");
          link.href = img.cloud_url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";

          const thumb = document.createElement("img");
          thumb.src = img.cloud_url;
          thumb.alt = img.filename || "image";
          thumb.style.width = "84px";
          thumb.style.height = "84px";
          thumb.style.objectFit = "cover";
          thumb.style.borderRadius = "6px";

          link.appendChild(thumb);
          row.appendChild(link);
        });

        card.appendChild(row);
        grid.appendChild(card);
      });
    } catch (err) {
      msg.textContent = "Error: " + err.message;
    }
  });
})();
