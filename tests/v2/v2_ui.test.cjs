const test = require('node:test');
const assert = require('node:assert/strict');
const inspector = require('../../frontend/v2-inspector.js');

test('codePointToUtf16 maps astral emoji surrogate pairs accurately', () => {
  const text = '🚀 Chốt phương án A 👨‍👩‍👧‍👦 ngay';
  const target = 'Chốt phương án A';
  // Python code-point indices: '🚀' is 1 code point, ' ' is 1 -> startCp = 2
  const startCp = 2;
  const endCp = startCp + [...target].length;
  const [s16, e16] = inspector.codePointToUtf16(text, startCp, endCp);
  assert.equal(text.slice(s16, e16), target);
  assert.ok(s16 > startCp, 'UTF-16 index advances past surrogate pair');
});

test('sliceHighlightedParts preserves untrusted HTML/script characters as plain text', () => {
  const xss = '<script>alert(1)</script> chốt gói A';
  const startCp = xss.indexOf('chốt gói A');
  const endCp = startCp + 'chốt gói A'.length;
  const parts = inspector.sliceHighlightedParts(xss, [
    { start_char: startCp, end_char: endCp, role: 'trigger' },
  ]);
  assert.equal(parts.length, 2);
  assert.equal(parts[0].text, '<script>alert(1)</script> ');
  assert.equal(parts[0].highlight, false);
  assert.equal(parts[1].text, 'chốt gói A');
  assert.equal(parts[1].highlight, true);
});

test('summarizeRunBanner explicitly surfaces partial status, coverage_incomplete, and engine mode', () => {
  const banner = inspector.summarizeRunBanner({
    engine: 'offline_rules',
    run_status: 'partial',
    coverage_incomplete: true,
    verification_incomplete: true,
    coverage: { coverage_mode: 'lexical_only' },
    stage_receipts: [{ status: 'ok' }, { status: 'timeout' }],
  });
  assert.match(banner.engineLabel, /không phải LLM/);
  assert.equal(banner.runStatus, 'partial');
  assert.equal(banner.receiptsOk, 1);
  assert.equal(banner.receiptsFailed, 1);
  assert.ok(banner.banners.some((b) => b.includes('PARTIAL')));
  assert.ok(banner.banners.some((b) => b.includes('coverage_incomplete')));
  assert.ok(banner.banners.some((b) => b.includes('lexical_only')));
});

test('exportDraftCSV neutralizes spreadsheet formula injection and labels historical owners', () => {
  const sampleResult = {
    engine: 'offline_rules',
    run_status: 'complete',
    coverage_incomplete: false,
    verification_incomplete: false,
    document: { raw_sha256: 'a'.repeat(64), utterances: [] },
    records: [
      {
        record_id: 'rec_1',
        kind: 'action',
        topic: '=CMD("calc")',
        content: '+SUM(A1:A2)',
        semantic_state: 'cancelled',
        execution_state: 'not_applicable',
        authority_state: 'unknown',
        publication_status: 'review_required',
        ready_for_export: false,
        owner_current: null,
        owner_history: [{ trigger_order: 1, op: 'set', value: 'Mai', note: 'historical' }],
        due_current: null,
        due_history: [],
        condition_current: null,
        condition_history: [],
        timeline: [{ trigger_order: 1, event_type: 'assignment', state_before: 'unverified', state_after: 'assigned', applied: true, trigger_span: { utterance_id: 'L001', quote: 'test' } }],
      },
    ],
    findings: [],
    unresolved_events: [],
    coverage: { candidates: [] },
  };
  const csv = inspector.exportDraftCSV(sampleResult);
  assert.ok(csv.includes('"\'=CMD(""calc"")"'), 'Leading = must be neutralized');
  assert.ok(csv.includes('"\'+SUM(A1:A2)"'), 'Leading + must be neutralized');
  assert.ok(csv.includes('[Lịch sử] Mai'), 'Historical owner must be labeled');
  assert.ok(csv.includes('DRAFT_REVIEW_REQUIRED'));

  const md = inspector.exportDraftMarkdown(sampleResult);
  assert.ok(md.includes('WARNING (DRAFT ONLY)'));
  assert.ok(md.includes('authority=`unknown`'));
});
