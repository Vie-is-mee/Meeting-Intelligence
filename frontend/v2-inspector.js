/* Meeting-Intelligence V2 Inspector: safe DOM rendering, UTF-16 span mapping,
 * history-vs-current views, review queue, and formula-safe draft export.
 * Never uses innerHTML on untrusted transcript/model text (XSS safe).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.MeetingV2Inspector = api;
})(globalThis, () => {
  /**
   * Convert half-open Unicode code-point offsets [startCp, endCp) into JS UTF-16
   * code-unit indices so astral emoji/surrogate pairs highlight accurately.
   */
  function codePointToUtf16(text, startCp, endCp) {
    const str = String(text ?? '');
    if (!Number.isInteger(startCp) || !Number.isInteger(endCp) || startCp < 0 || endCp < startCp) {
      throw new Error('Invalid code-point offsets.');
    }
    let cpIndex = 0;
    let u16Index = 0;
    let startU16 = null;
    let endU16 = null;
    for (const ch of str) {
      if (cpIndex === startCp) startU16 = u16Index;
      if (cpIndex === endCp) {
        endU16 = u16Index;
        break;
      }
      cpIndex += 1;
      u16Index += ch.length;
    }
    if (cpIndex === startCp && startU16 === null) startU16 = u16Index;
    if (cpIndex === endCp && endU16 === null) endU16 = u16Index;
    if (startU16 === null || endU16 === null) {
      throw new Error(`Code-point range [${startCp}, ${endCp}) out of bounds (len=${cpIndex}).`);
    }
    return [startU16, endU16];
  }

  /**
   * Slice an utterance into safe plain-text + highlighted segments without HTML string building.
   */
  function sliceHighlightedParts(text, spans) {
    const str = String(text ?? '');
    if (!Array.isArray(spans) || spans.length === 0) {
      return [{ text: str, highlight: false, role: null }];
    }
    const ranges = [];
    for (const sp of spans) {
      try {
        const [s, e] = codePointToUtf16(str, sp.start_char, sp.end_char);
        if (e > s) ranges.push({ start: s, end: e, role: sp.role || 'support' });
      } catch (_) {
        // Ignore out-of-bounds span defensively
      }
    }
    ranges.sort((a, b) => a.start - b.start || a.end - b.end);
    const parts = [];
    let cursor = 0;
    for (const r of ranges) {
      const s = Math.max(r.start, cursor);
      if (s >= r.end) continue;
      if (s > cursor) parts.push({ text: str.slice(cursor, s), highlight: false, role: null });
      parts.push({ text: str.slice(s, r.end), highlight: true, role: r.role });
      cursor = r.end;
    }
    if (cursor < str.length) parts.push({ text: str.slice(cursor), highlight: false, role: null });
    return parts.length ? parts : [{ text: str, highlight: false, role: null }];
  }

  function summarizeRunBanner(result) {
    const engineLabels = {
      offline_rules: 'V2 Offline Rules (không phải LLM)',
      mock: 'V2 Mock / Fixture (không phải model thật)',
      replay: 'V2 Replay (phát lại sự kiện đã lưu)',
      llm_api: 'V2 Live LLM API',
      local_model: 'V2 Local Model',
    };
    const status = result?.run_status || 'unknown';
    const covIncomplete = Boolean(result?.coverage_incomplete);
    const verIncomplete = Boolean(result?.verification_incomplete);
    const receipts = Array.isArray(result?.stage_receipts) ? result.stage_receipts : [];
    const okReceipts = receipts.filter((r) => r.status === 'ok').length;
    const failedReceipts = receipts.length - okReceipts;
    const banners = [];
    if (status !== 'complete') {
      banners.push(`Trạng thái lượt chạy: ${status.toUpperCase()} — không được coi là đầy đủ.`);
    }
    if (covIncomplete) {
      banners.push('Cảnh báo: coverage_incomplete=true (chưa quét hết toàn bộ core chunks).');
    }
    if (verIncomplete) {
      banners.push('Cảnh báo: verification_incomplete=true (kiểm chứng/audit chưa hoàn tất).');
    }
    if (result?.coverage?.coverage_mode === 'lexical_only') {
      banners.push('Chế độ phủ nguồn: lexical_only (luật từ khóa, không khẳng định phủ ngữ nghĩa tuyệt đối).');
    }
    return {
      engine: result?.engine || 'unknown',
      engineLabel: engineLabels[result?.engine] || `V2 (${result?.engine || 'unknown'})`,
      runStatus: status,
      coverageIncomplete: covIncomplete,
      verificationIncomplete: verIncomplete,
      receiptsTotal: receipts.length,
      receiptsOk: okReceipts,
      receiptsFailed: failedReceipts,
      banners,
    };
  }

  function formatRecordCurrentVsHistory(record) {
    const due = record?.due_current;
    const dueSummary = due
      ? {
          raw: due.raw,
          normalized: due.normalized_start
            ? due.normalized_end && due.normalized_end !== due.normalized_start
              ? `${due.normalized_start}..${due.normalized_end}`
              : due.normalized_start
            : null,
          precision: due.precision,
          relation: due.relation,
          timezone: due.timezone,
          status: due.resolution_status,
          reason: due.reason || null,
        }
      : null;

    const ownerHist = (record?.owner_history || []).map((h) => ({
      order: h.trigger_order,
      op: h.op,
      value: h.value,
      note: h.note || null,
      label: '[Lịch sử]',
    }));
    const dueHist = (record?.due_history || []).map((h) => ({
      order: h.trigger_order,
      op: h.op,
      value: h.value,
      status: h.temporal?.resolution_status || null,
      note: h.note || null,
      label: '[Lịch sử]',
    }));
    const condHist = (record?.condition_history || []).map((h) => ({
      order: h.trigger_order,
      op: h.op,
      value: h.value,
      note: h.note || null,
      label: '[Lịch sử]',
    }));

    return {
      recordId: record.record_id,
      kind: record.kind,
      topic: record.topic,
      content: record.content,
      semanticState: record.semantic_state,
      executionState: record.execution_state,
      authorityState: record.authority_state || 'unknown',
      authorityNote: 'Trạng thái phát biểu trong họp — KHÔNG phải phê duyệt tổ chức.',
      publicationStatus: record.publication_status,
      readyForExport: Boolean(record.ready_for_export),
      current: {
        owner: record.owner_current ?? null,
        supporter: record.supporter_current ?? null,
        due: dueSummary,
        condition: record.condition_current ?? null,
        blockReason: record.block_reason_current ?? null,
      },
      history: {
        owners: ownerHist,
        dues: dueHist,
        conditions: condHist,
      },
      timeline: (record.timeline || []).map((step) => ({
        order: step.trigger_order,
        eventType: step.event_type,
        from: step.state_before,
        to: step.state_after,
        applied: step.applied,
        rejectedReason: step.rejected_reason || null,
        quote: step.trigger_span?.quote || '',
        utteranceId: step.trigger_span?.utterance_id || '',
      })),
    };
  }

  function buildReviewQueue(result) {
    const findings = (result?.findings || []).filter((f) => f.disposition !== 'rejected');
    const unresolvedLinks = result?.unresolved_events || [];
    const uncoveredCoverage = (result?.coverage?.candidates || []).filter(
      (c) => c.status === 'uncovered' || c.status === 'deferred' || c.status === 'needs_review'
    );
    return {
      findings,
      unresolvedLinks,
      uncoveredCoverage,
      totalItems: findings.length + unresolvedLinks.length + uncoveredCoverage.length,
    };
  }

  function sanitizeCsvCell(value) {
    let text = String(value ?? '');
    if (/^[\s]*[=+\-@]/u.test(text) || /^[\t\r\n]/u.test(text)) {
      text = "'" + text;
    }
    return '"' + text.replaceAll('"', '""') + '"';
  }

  function exportDraftJSON(result) {
    return {
      format: 'meeting-intelligence-v2-draft-export',
      warning:
        'BẢN NHÁP (DRAFT) — Chỉ phục vụ rà soát cục bộ; KHÔNG tự động tạo việc, gửi email hay phê duyệt tổ chức.',
      engine: result.engine,
      run_status: result.run_status,
      coverage_incomplete: Boolean(result.coverage_incomplete),
      verification_incomplete: Boolean(result.verification_incomplete),
      source_sha256: result.document?.raw_sha256 || null,
      records: (result.records || []).map(formatRecordCurrentVsHistory),
      review_queue: buildReviewQueue(result),
    };
  }

  function exportDraftMarkdown(result) {
    const banner = summarizeRunBanner(result);
    const lines = [
      `# DRAFT — Meeting-Intelligence V2 Export (${banner.engineLabel})`,
      '',
      '> **WARNING (DRAFT ONLY):** No automatic external actions or organizational approval. Verify against source spans before use.',
      `- Run Status: \`${banner.runStatus}\` | Coverage Incomplete: \`${banner.coverageIncomplete}\` | Verification Incomplete: \`${banner.verificationIncomplete}\``,
      '',
      '## Records (Current vs History)',
    ];
    for (const rawRec of result.records || []) {
      const r = formatRecordCurrentVsHistory(rawRec);
      lines.push(
        `- **[${r.kind}] ${r.topic}** — semantic=\`${r.semanticState}\` | publication=\`${r.publicationStatus}\` | ready_for_export=\`${r.readyForExport}\` | authority=\`${r.authorityState}\``
      );
      if (r.content) lines.push(`  - Content: ${r.content}`);
      if (r.current.owner) lines.push(`  - Current Owner: ${r.current.owner}`);
      if (r.history.owners.length) {
        lines.push(`  - Owner History [Lịch sử]: ${r.history.owners.map((h) => `${h.value ?? 'null'} (L#${h.order})`).join(' -> ')}`);
      }
      if (r.current.due) {
        lines.push(`  - Current Due: ${r.current.due.raw} (status=${r.current.due.status}, norm=${r.current.due.normalized ?? 'null'})`);
      }
      if (r.current.condition) lines.push(`  - Current Condition: ${r.current.condition}`);
      if (r.current.blockReason) lines.push(`  - Block Reason: ${r.current.blockReason}`);
    }
    return lines.join('\n') + '\n';
  }

  function exportDraftCSV(result) {
    const headers = [
      'export_banner',
      'record_id',
      'kind',
      'topic',
      'content',
      'semantic_state',
      'execution_state',
      'publication_status',
      'ready_for_export',
      'authority_state',
      'owner_current',
      'owner_history_labeled',
      'due_raw',
      'due_normalized',
      'due_status',
      'condition_current',
      'source_utterances',
    ];
    const rows = (result.records || []).map((rec) => {
      const f = formatRecordCurrentVsHistory(rec);
      const utts = [...new Set((rec.timeline || []).map((s) => s.trigger_span?.utterance_id).filter(Boolean))];
      const histOwners = f.history.owners.map((h) => `[Lịch sử] ${h.value ?? 'null'}`).join(' -> ');
      const vals = [
        f.readyForExport ? 'DRAFT_MACHINE_SUPPORTED' : 'DRAFT_REVIEW_REQUIRED',
        f.recordId,
        f.kind,
        f.topic,
        f.content ?? '',
        f.semanticState,
        f.executionState,
        f.publicationStatus,
        String(f.readyForExport),
        f.authorityState,
        f.current.owner ?? '',
        histOwners,
        f.current.due?.raw ?? '',
        f.current.due?.normalized ?? '',
        f.current.due?.status ?? '',
        f.current.condition ?? '',
        utts.join('; '),
      ];
      return vals.map(sanitizeCsvCell).join(',');
    });
    return '\ufeff' + [headers.map(sanitizeCsvCell).join(','), ...rows].join('\r\n');
  }

  function mountV2Inspector() {
    if (typeof document === 'undefined') return;
    const btn = document.getElementById('v2-run-offline');
    const panel = document.getElementById('v2-inspector-root');
    if (!btn || !panel) return;
    let lastV2Result = null;

    const statusEl = document.getElementById('v2-status-banner');
    const recordsEl = document.getElementById('v2-records-list');
    const queueEl = document.getElementById('v2-review-queue');
    const exportJsonBtn = document.getElementById('v2-export-draft-json');
    const exportCsvBtn = document.getElementById('v2-export-draft-csv');

    function renderSafe(result) {
      lastV2Result = result;
      const banner = summarizeRunBanner(result);
      statusEl.textContent = '';
      const head = document.createElement('strong');
      head.textContent = `${banner.engineLabel} · run_status=${banner.runStatus} · receipts=${banner.receiptsOk}/${banner.receiptsTotal}`;
      statusEl.appendChild(head);
      for (const msg of banner.banners) {
        const p = document.createElement('div');
        p.textContent = msg;
        statusEl.appendChild(p);
      }

      recordsEl.textContent = '';
      if (!result.records?.length) {
        const empty = document.createElement('p');
        empty.textContent =
          result.run_status === 'complete'
            ? 'Không có bản ghi công việc (abstention hoàn tất).'
            : 'Chưa có bản ghi; lượt chạy chưa hoàn tất (partial/failed).';
        recordsEl.appendChild(empty);
      } else {
        for (const rec of result.records) {
          const v = formatRecordCurrentVsHistory(rec);
          const card = document.createElement('article');
          card.className = 'v2-card';
          const title = document.createElement('h4');
          title.textContent = `[${v.kind}] ${v.topic} — ${v.semanticState} (${v.publicationStatus})`;
          card.appendChild(title);
          const meta = document.createElement('div');
          meta.className = 'v2-meta';
          meta.textContent =
            `Current owner: ${v.current.owner ?? '—'} | Current due: ${v.current.due?.raw ?? '—'}` +
            (v.current.due?.normalized ? ` (${v.current.due.normalized})` : '') +
            ` | Authority: ${v.authorityState} | Ready: ${v.readyForExport}`;
          card.appendChild(meta);
          if (v.history.owners.length) {
            const h = document.createElement('div');
            h.className = 'v2-history';
            h.textContent = `Lịch sử người phụ trách [Lịch sử]: ${v.history.owners.map((x) => x.value ?? 'unknown').join(' → ')}`;
            card.appendChild(h);
          }
          // Render source highlight snippets strictly with textContent (XSS-safe!)
          const uttMap = Object.fromEntries((result.document?.utterances || []).map((u) => [u.id, u]));
          for (const step of rec.timeline || []) {
            const sp = step.trigger_span;
            const u = sp && uttMap[sp.utterance_id];
            if (!u) continue;
            const row = document.createElement('div');
            row.className = 'v2-snippet';
            const tag = document.createElement('code');
            tag.textContent = `${u.id} (${step.event_type}): `;
            row.appendChild(tag);
            for (const part of sliceHighlightedParts(u.text, [sp])) {
              if (part.highlight) {
                const mk = document.createElement('mark');
                mk.textContent = part.text;
                row.appendChild(mk);
              } else {
                row.appendChild(document.createTextNode(part.text));
              }
            }
            card.appendChild(row);
          }
          recordsEl.appendChild(card);
        }
      }

      const q = buildReviewQueue(result);
      queueEl.textContent = '';
      const qTitle = document.createElement('p');
      qTitle.textContent = `Hàng đợi rà soát V2: ${q.findings.length} finding(s), ${q.unresolvedLinks.length} unresolved link(s), ${q.uncoveredCoverage.length} coverage gap(s).`;
      queueEl.appendChild(qTitle);
      for (const f of q.findings) {
        const item = document.createElement('div');
        item.className = 'v2-queue-item';
        item.textContent = `[${f.severity}/${f.category}] field=${f.field || 'record'}: ${f.reason}`;
        queueEl.appendChild(item);
      }
      if (exportJsonBtn) exportJsonBtn.disabled = false;
      if (exportCsvBtn) exportCsvBtn.disabled = false;
    }

    btn.addEventListener('click', async () => {
      const tx = document.getElementById('transcript')?.value || '';
      const anchor = document.getElementById('v2-anchor')?.value?.trim() || null;
      if (!tx.trim()) {
        statusEl.textContent = 'Nhập transcript trước khi chạy V2 offline.';
        return;
      }
      statusEl.textContent = 'Đang chạy V2 offline pipeline...';
      try {
        const apiBase = (globalThis.MEETING_CONFIG?.apiBaseUrl || '').replace(/\/+$/, '');
        const res = await fetch(`${apiBase}/api/v2/analyze`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            transcript: tx,
            engine: 'offline_rules',
            meeting_started_at: anchor,
            timezone: anchor ? 'Asia/Ho_Chi_Minh' : null,
          }),
        });
        const contentType = res.headers?.get?.('content-type') || '';
        if (!contentType.includes('application/json')) {
          statusEl.textContent =
            'Bản demo tĩnh không có backend /api/v2/analyze. Chạy "python -X utf8 web.py" trên máy cục bộ rồi mở http://127.0.0.1:8765 để chạy V2 offline.';
          return;
        }
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        renderSafe(data.result);
      } catch (err) {
        statusEl.textContent = `Không gọi được /api/v2/analyze: ${err.message}`;
      }
    });

    function triggerDownload(filename, content, mime) {
      const blob = new Blob([content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    }

    if (exportJsonBtn) {
      exportJsonBtn.addEventListener('click', () => {
        if (!lastV2Result) return;
        triggerDownload(
          'meeting-v2-draft.json',
          JSON.stringify(exportDraftJSON(lastV2Result), null, 2),
          'application/json;charset=utf-8'
        );
      });
    }
    if (exportCsvBtn) {
      exportCsvBtn.addEventListener('click', () => {
        if (!lastV2Result) return;
        triggerDownload('meeting-v2-draft.csv', exportDraftCSV(lastV2Result), 'text/csv;charset=utf-8');
      });
    }
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', mountV2Inspector);
  }

  return {
    codePointToUtf16,
    sliceHighlightedParts,
    summarizeRunBanner,
    formatRecordCurrentVsHistory,
    buildReviewQueue,
    sanitizeCsvCell,
    exportDraftJSON,
    exportDraftMarkdown,
    exportDraftCSV,
  };
});
