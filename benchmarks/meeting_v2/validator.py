"""Benchmark dataset integrity, leakage, near-duplicate, and span validator."""
from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _char_shingles(text: str, k: int = 5) -> set[str]:
    norm = " ".join(unicodedata.normalize("NFC", text).casefold().split())
    if len(norm) <= k:
        return {norm}
    return {norm[i : i + k] for i in range(len(norm) - k + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def validate_benchmark_manifest(manifest_path: Path, *, near_dup_threshold: float = 0.85) -> dict[str, Any]:
    """Validate checksums, group/template split isolation, physical gold separation, and exact spans."""
    manifest_path = Path(manifest_path)
    root = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Verify file checksums
    for rel, expected_sha in manifest.get("files_sha256", {}).items():
        target = (root / rel).resolve()
        if not target.is_relative_to(root.resolve()):
            errors.append(f"Path escape in manifest: {rel}")
            continue
        if not target.is_file():
            errors.append(f"Missing manifest file: {rel}")
            continue
        actual = _sha256_file(target)
        if actual != expected_sha:
            errors.append(f"SHA256 mismatch for {rel}: expected {expected_sha[:12]} != actual {actual[:12]}")

    # 2. Load all inputs & golds per track/split
    forbidden_input_keys = {
        "required_records",
        "gold_events",
        "planted_errors",
        "forbidden_claims",
        "expected_assertions",
        "latent_events",
    }

    groups_by_split: dict[str, set[str]] = {}
    templates_by_split: dict[str, set[str]] = {}
    transcripts_by_split: dict[str, list[tuple[str, str, set[str]]]] = {}
    inputs_by_case: dict[str, dict[str, Any]] = {}
    golds_by_case: dict[str, dict[str, Any]] = {}

    for rel in sorted(manifest.get("files_sha256", {})):
        full = root / rel
        if not full.is_file():
            continue
        rows = [json.loads(line) for line in full.read_text(encoding="utf-8").splitlines() if line.strip()]
        if rel.startswith("inputs/"):
            for r in rows:
                cid = r["case_id"]
                sp = r["split"]
                inputs_by_case[cid] = r
                groups_by_split.setdefault(sp, set()).add(r["group_id"])
                if r.get("template_family"):
                    templates_by_split.setdefault(sp, set()).add(r["template_family"])
                # Check physical gold separation: no gold keys inside inputs!
                leaked_keys = forbidden_input_keys & set(r.keys())
                if leaked_keys:
                    errors.append(f"Gold/latent leakage in input case {cid}: {sorted(leaked_keys)}")
                # Check transcript SHA256
                if hashlib.sha256(r["transcript"].encode("utf-8")).hexdigest() != r["source_sha256"]:
                    errors.append(f"source_sha256 mismatch inside input case {cid}")
                if r.get("track") == "D1_MeetingSim_VI":
                    transcripts_by_split.setdefault(sp, []).append(
                        (cid, r["group_id"], _char_shingles(r["transcript"]))
                    )
        elif rel.startswith("gold/"):
            for g in rows:
                golds_by_case[g["case_id"]] = g

    # 3. Split leakage checks: ZERO group_id or template_family overlap across splits!
    splits = sorted(groups_by_split.keys())
    for i, s1 in enumerate(splits):
        for s2 in splits[i + 1 :]:
            g_overlap = groups_by_split[s1] & groups_by_split[s2]
            if g_overlap:
                errors.append(f"Group leakage between {s1} and {s2}: {sorted(g_overlap)[:5]}")
            t_overlap = templates_by_split.get(s1, set()) & templates_by_split.get(s2, set())
            if t_overlap:
                errors.append(f"Template family leakage between {s1} and {s2}: {sorted(t_overlap)[:5]}")

    # 4. Cross-split near-duplicate audit on D1 transcripts
    near_dups: list[dict[str, Any]] = []
    for i, s1 in enumerate(splits):
        for s2 in splits[i + 1 :]:
            for cid1, gid1, sh1 in transcripts_by_split.get(s1, []):
                for cid2, gid2, sh2 in transcripts_by_split.get(s2, []):
                    sim = _jaccard(sh1, sh2)
                    if sim >= near_dup_threshold:
                        near_dups.append({"case_a": cid1, "case_b": cid2, "jaccard": round(sim, 4)})
    if near_dups:
        errors.append(f"Cross-split near-duplicate transcripts >= {near_dup_threshold}: {near_dups[:3]}")

    # 5. Validate every gold trigger span against exact utterance text in its input transcript
    for cid, g in golds_by_case.items():
        if cid not in inputs_by_case:
            errors.append(f"Gold case {cid} missing matching input case.")
            continue
        inp = inputs_by_case[cid]
        # Build simple L001.. utterance lookup matching exact pipe-rendered transcript
        utt_texts: dict[str, str] = {}
        for line_idx, line in enumerate(inp["transcript"].splitlines(), start=1):
            parts = line.split(" | ")
            text = parts[-1] if len(parts) >= 2 else line
            utt_texts[f"L{line_idx:03d}"] = text
        for gev in g.get("gold_events", []):
            sp = gev["trigger_span"]
            u_txt = utt_texts.get(sp["utterance_id"])
            if u_txt is None:
                errors.append(f"Gold event {gev['gold_event_id']} references unknown utterance {sp['utterance_id']}")
                continue
            if u_txt[sp["start_char"] : sp["end_char"]] != sp["quote"]:
                errors.append(
                    f"Gold span quote mismatch on {cid}/{sp['utterance_id']}[{sp['start_char']}:{sp['end_char']}]"
                )

    return {
        "valid": len(errors) == 0,
        "total_input_cases": len(inputs_by_case),
        "total_gold_cases": len(golds_by_case),
        "splits": {s: len(groups_by_split[s]) for s in splits},
        "near_duplicate_cross_split_pairs": len(near_dups),
        "errors": errors,
        "warnings": warnings,
    }
