#!/usr/bin/env python3
"""
tools/quality_audit.py — Comprehensive deterministic quality scanner,
stratified sample packet builder, and report aggregator for ytb.

Standard-library Python 3 only. Read-only on transcript/alignment data.
Outputs scratch data to _work/quality_audit/ and final reports to _meta/ and root.
"""

import argparse
import glob
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK_DIR = os.path.join(ROOT, "_work", "quality_audit")
PACKETS_DIR = os.path.join(WORK_DIR, "packets")
RESULTS_DIR = os.path.join(WORK_DIR, "results")

# --- Compiled regex detectors ---
RE_PUNCT = re.compile(r"[.،؛؟!:]")
RE_LONE_QUOTE = re.compile(r"^\s*[\"\u00ab\u00bb\u201c\u201d]\s*$")
RE_DOUBLED_QUOTE = re.compile(r"\"\"|««|»»|«\s*»|\"\s*\"|«[^»\n]{0,20}«|»[^«\n]{0,20}»")
RE_MID_WORD_SPLIT = re.compile(r"([\u0621-\u064A]{2,4})\n\s*\n(\1[\u0621-\u064A]+)")
RE_EN_LEAK = re.compile(
    r"(?im)(?:^\s*thought\b|\bnow\s+let'?s\b|\blet\s+me\s+(?:check|transcribe|listen|review)\b|"
    r"\bhere\s+is\s+the\s+(?:transcript|arabic|full)|\bi\s+will\s+transcribe\b|"
    r"\bverbatim\s+transcript|\bthe\s+speaker\s+(?:is|says|continues)\b|"
    r"\bstart\s+transcribing\b|\[inaudible\]|\[music\]|^\s*```|^\s*#{2,}\s)"
)
RE_AR_LEAK = re.compile(
    r"(?:دعنا نتأكد|التفريغ بدقة|إليك التفريغ|سأقوم بتفريغ|من الثانية الأولى حتى آخر ثانية|"
    r"بالضبط كما تم سماعه|انتهى التفريغ|النص المفرّ?غ|بناءً على المقطع الصوتي|"
    r"التسجيل الصوتي|سأبدأ بتفريغ|ملاحظة\s*:\s*(?:قد|هذا|تم)\s*تفريغ|"
    r"حرفياً دون تلخيص|دون حذف أو تعديل|إليك النص الكامل)"
)
RE_WHISPER_HALLUC = re.compile(
    r"(?:اشتركوا في القناة|لا تنسوا الاشتراك|شكراً للمشاهدة|شكرا للمشاهدة|"
    r"ترجمة نانسي|تفعيل الجرس|ادعمونا باللايك|سبسكرايب|اشترك في القناة|"
    r"الرجاء الاشتراك|شكرًا للمشاهدة|تابعونا على|لايك وشير)"
)
RE_STUTTER_DOTS = re.compile(r"([\u0621-\u064A]{2,})\.\.\.\s*\1\.\.\.\s*\1")
RE_STUTTER_WORD = re.compile(r"\b([\u0621-\u064A]{2,})(?:\s+\1){4,}\b")
RE_SCRIPT_NOISE = re.compile(
    r"[\ufffd\u0400-\u04ff\u0590-\u05ff\u0900-\u097f\u0e00-\u0e7f"
    r"\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]"
)
RE_TIMESTAMP = re.compile(r"(?:\[|\()?\b\d{1,2}:\d{2}(?::\d{2})?\b(?:\]|\))?")
RE_LATIN_WORD = re.compile(r"\b[A-Za-z]{4,}\b")
RE_HEADER_LEAK = re.compile(r"(?:الفيديو\s*:\s*https?://|https?://(?:www\.)?youtu(?:\.be|be\.com))")
RE_AR_TOKEN = re.compile(r"[\u0621-\u064A]+")


def normalize_ar_token(w: str) -> str:
    w = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", w)
    w = w.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه")
    return w


def detect_near_dups(text: str, ngram: int = 14, window: int = 200) -> list:
    tokens = [normalize_ar_token(t) for t in RE_AR_TOKEN.findall(text)]
    if len(tokens) < ngram * 2:
        return []
    seen = {}
    hits = []
    last_hit_pos = -999
    for i in range(len(tokens) - ngram + 1):
        g = tuple(tokens[i : i + ngram])
        # ignore very common religious formulas repeated naturally
        joined = " ".join(g)
        if any(
            f in joined
            for f in (
                "صلي الله عليه وسلم",
                "بسم الله الرحمن الرحيم",
                "لا اله الا الله",
                "رضي الله عنه",
                "سبحانه وتعالي",
                "الحمد لله رب العالمين",
                "اشهد ان لا اله",
                "اللهم صل علي",
            )
        ):
            continue
        prev = seen.get(g)
        if prev is not None and (i - prev) >= ngram and (i - prev) <= window:
            if i - last_hit_pos > ngram:
                hits.append({"pos": i, "gap": i - prev, "phrase": joined})
                last_hit_pos = i
        seen[g] = i
    return hits


def analyze_txt(path: str) -> dict:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    chars = len(text)
    stripped = text.strip()
    words_list = stripped.split()
    words = len(words_list)
    lines_all = text.splitlines()
    non_empty_lines = [ln for ln in lines_all if ln.strip()]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", stripped) if p.strip()]

    punct_cnt = len(RE_PUNCT.findall(text))
    punct_per_100w = round(punct_cnt * 100.0 / max(1, words), 2)

    # Quote-stitching detection
    lone_q = sum(1 for ln in lines_all if RE_LONE_QUOTE.match(ln))
    unclosed_para_q = 0
    for ln in non_empty_lines:
        s = ln.strip()
        if len(s) >= 80:
            starts_q = s.startswith('"') or s.startswith("“")
            ends_q = s.endswith('"') or s.endswith("”")
            q_cnt = s.count('"') + s.count("“") + s.count("”")
            if (starts_q and not ends_q and q_cnt % 2 == 1) or (ends_q and not starts_q and q_cnt % 2 == 1):
                unclosed_para_q += 1
    doubled_q = len(RE_DOUBLED_QUOTE.findall(text))
    mid_word_splits = RE_MID_WORD_SPLIT.findall(text)
    total_dq = text.count('"')
    odd_dq = (total_dq % 2 == 1) and total_dq >= 3

    has_quote_stitch = (
        lone_q > 0
        or unclosed_para_q >= 2
        or doubled_q >= 2
        or len(mid_word_splits) > 0
        or (unclosed_para_q >= 1 and odd_dq)
    )

    en_leaks = [m.group(0).strip() for m in RE_EN_LEAK.finditer(text)]
    ar_leaks = [m.group(0).strip() for m in RE_AR_LEAK.finditer(text)]
    whisper_hits = [m.group(0).strip() for m in RE_WHISPER_HALLUC.finditer(text)]
    stutter_hits = [m.group(0) for m in RE_STUTTER_DOTS.finditer(text)] + [
        m.group(0) for m in RE_STUTTER_WORD.finditer(text)
    ]
    script_noise = RE_SCRIPT_NOISE.findall(text)
    timestamps = RE_TIMESTAMP.findall(text)
    latin_words = RE_LATIN_WORD.findall(text)
    header_leak = bool(RE_HEADER_LEAK.search(text[:500]))
    near_dups = detect_near_dups(text)

    first_line = non_empty_lines[0].strip() if non_empty_lines else ""
    last_line = non_empty_lines[-1].strip() if non_empty_lines else ""
    mid_start = first_line.startswith("...") or first_line.startswith("…")
    ultra_short = chars < 300 or words < 50
    low_punct = words >= 150 and punct_per_100w < 2.0
    wall_of_text = chars >= 3000 and len(paragraphs) <= 2 and len(non_empty_lines) <= 4

    return {
        "chars": chars,
        "words": words,
        "lines": len(non_empty_lines),
        "paragraphs": len(paragraphs),
        "punct_per_100w": punct_per_100w,
        "ultra_short": ultra_short,
        "low_punct": low_punct,
        "wall_of_text": wall_of_text,
        "mid_start": mid_start,
        "has_quote_stitch": has_quote_stitch,
        "quote_stitch_detail": {
            "lone_q": lone_q,
            "unclosed_para_q": unclosed_para_q,
            "doubled_q": doubled_q,
            "mid_word_splits": len(mid_word_splits),
            "total_dq": total_dq,
        },
        "en_leak_cnt": len(en_leaks),
        "ar_leak_cnt": len(ar_leaks),
        "llm_leak_samples": (en_leaks + ar_leaks)[:5],
        "whisper_halluc_cnt": len(whisper_hits),
        "whisper_samples": whisper_hits[:3],
        "stutter_cnt": len(stutter_hits),
        "stutter_samples": stutter_hits[:3],
        "near_dup_cnt": len(near_dups),
        "near_dup_samples": [d["phrase"] for d in near_dups[:3]],
        "script_noise_cnt": len(script_noise),
        "timestamp_cnt": len(timestamps),
        "latin_word_cnt": len(latin_words),
        "header_leak": header_leak,
        "first_line_preview": first_line[:120],
        "last_line_preview": last_line[-120:] if last_line else "",
    }


def analyze_align(path: str) -> dict:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        d = json.load(f)

    x = d.get("x") or []
    meta = d.get("align_meta") or {}
    total = len(x)
    if total == 0:
        return {
            "align_words": 0,
            "aligned_a": 0,
            "interp_i": 0,
            "interp_pct": 0.0,
            "max_consec_i": 0,
            "drift_clusters_12": [],
            "has_long_drift": False,
            "audio_span_pct": meta.get("audio_span_pct", 0.0),
            "cov": d.get("cov", 0.0),
            "dur_s": d.get("dur", 0.0),
            "engine": meta.get("engine", ""),
        }

    aligned_a = 0
    interp_i = 0
    max_consec = 0
    cur_consec = 0

    # Also build merged 'i' clusters bridging <= 2 'a' words
    i_indices = []
    for idx, rec in enumerate(x):
        flag = rec[3] if len(rec) >= 4 else "a"
        if flag == "i":
            interp_i += 1
            cur_consec += 1
            if cur_consec > max_consec:
                max_consec = cur_consec
            i_indices.append(idx)
        else:
            aligned_a += 1
            cur_consec = 0

    clusters = []
    if i_indices:
        c_start = i_indices[0]
        c_end = i_indices[0]
        c_i_cnt = 1
        for idx in i_indices[1:]:
            if idx - c_end <= 3:  # bridge at most 2 'a' words
                c_end = idx
                c_i_cnt += 1
            else:
                if c_i_cnt >= 12:
                    s_t = x[c_start][1] if len(x[c_start]) >= 3 else 0.0
                    e_t = x[c_end][2] if len(x[c_end]) >= 3 else 0.0
                    dur = max(0.01, round(e_t - s_t, 2))
                    tot_w = c_end - c_start + 1
                    snip = " ".join(str(r[0]) for r in x[c_start : min(c_end + 1, c_start + 30)])
                    clusters.append({
                        "start_idx": c_start,
                        "end_idx": c_end,
                        "start_s": round(s_t, 1),
                        "end_s": round(e_t, 1),
                        "dur_s": dur,
                        "i_words": c_i_cnt,
                        "total_words": tot_w,
                        "wps": round(tot_w / dur, 2),
                        "snippet": snip[:220],
                    })
                c_start = idx
                c_end = idx
                c_i_cnt = 1
        if c_i_cnt >= 12:
            s_t = x[c_start][1] if len(x[c_start]) >= 3 else 0.0
            e_t = x[c_end][2] if len(x[c_end]) >= 3 else 0.0
            dur = max(0.01, round(e_t - s_t, 2))
            tot_w = c_end - c_start + 1
            snip = " ".join(str(r[0]) for r in x[c_start : min(c_end + 1, c_start + 30)])
            clusters.append({
                "start_idx": c_start,
                "end_idx": c_end,
                "start_s": round(s_t, 1),
                "end_s": round(e_t, 1),
                "dur_s": dur,
                "i_words": c_i_cnt,
                "total_words": tot_w,
                "wps": round(tot_w / dur, 2),
                "snippet": snip[:220],
            })

    return {
        "align_words": total,
        "aligned_a": aligned_a,
        "interp_i": interp_i,
        "interp_pct": round(interp_i * 100.0 / total, 4),
        "max_consec_i": max_consec,
        "drift_clusters_12": clusters,
        "has_long_drift": len(clusters) > 0,
        "audio_span_pct": meta.get("audio_span_pct", 0.0),
        "cov": d.get("cov", 0.0),
        "dur_s": d.get("dur", 0.0),
        "engine": meta.get("engine", ""),
    }


def sample_indices(n: int) -> list:
    if n <= 0:
        return []
    if n < 100:
        k = min(n, 5)
    else:
        k = 5 * math.ceil(n / 100)
    if k >= n:
        return list(range(n))
    idxs = sorted({round(j * (n - 1) / (k - 1)) for j in range(k)})
    # guarantee exact k indices
    pos = 0
    while len(idxs) < k:
        if pos not in idxs:
            idxs.append(pos)
            idxs.sort()
        pos += 1
    return idxs[:k]


def cmd_scan():
    t0 = time.time()
    os.makedirs(WORK_DIR, exist_ok=True)
    cat = json.load(open(os.path.join(ROOT, "catalog.json"), encoding="utf-8"))

    all_series = []
    sheikh_summaries = []
    tot_lessons = 0
    tot_aligned = 0

    for sh in cat["sheikhs"]:
        slug = sh["slug"]
        if slug == "khutab":
            continue
        sh_dir = os.path.join(ROOT, slug)
        idx_p = os.path.join(sh_dir, "_index.json")
        if not os.path.exists(idx_p):
            continue
        sh_idx = json.load(open(idx_p, encoding="utf-8"))
        sh_name = sh_idx.get("name_display") or sh_idx.get("name") or slug

        sh_series_list = []
        for ser in sh_idx.get("series", []):
            sk = ser["key"]
            ser_dir = os.path.join(sh_dir, sk)
            if not os.path.isdir(ser_dir):
                continue
            txt_files = sorted(
                f for f in os.listdir(ser_dir) if f.endswith(".txt") and not f.startswith("_")
            )
            if not txt_files:
                continue

            lessons_data = []
            for tf in txt_files:
                stem = tf[:-4]
                txt_path = os.path.join(ser_dir, tf)
                t_info = analyze_txt(txt_path)
                align_path = os.path.join(ser_dir, stem + ".align.json")
                a_info = None
                if os.path.exists(align_path) and os.path.getsize(align_path) > 200:
                    try:
                        a_info = analyze_align(align_path)
                        tot_aligned += 1
                    except Exception as e:
                        a_info = {"error": str(e)}
                tot_lessons += 1
                lessons_data.append({
                    "stem": stem,
                    "file": tf,
                    "rel_path": f"{slug}/{sk}/{tf}",
                    "txt": t_info,
                    "align": a_info,
                })

            n = len(lessons_data)
            s_idxs = sample_indices(n)
            aligned_lessons = [l for l in lessons_data if l["align"] and "interp_pct" in l["align"]]
            tot_a_words = sum(l["align"]["align_words"] for l in aligned_lessons)
            tot_i_words = sum(l["align"]["interp_i"] for l in aligned_lessons)
            weighted_interp_pct = round(tot_i_words * 100.0 / tot_a_words, 4) if tot_a_words > 0 else None
            mean_interp_pct = (
                round(sum(l["align"]["interp_pct"] for l in aligned_lessons) / len(aligned_lessons), 4)
                if aligned_lessons
                else None
            )

            ser_summary = {
                "sheikh_slug": slug,
                "sheikh_name": sh_name,
                "series_key": sk,
                "series_id": f"{slug}/{sk}",
                "title": ser.get("title", sk),
                "category": ser.get("category", ""),
                "declared_total": ser.get("declared_total", n),
                "lesson_count": n,
                "aligned_count": len(aligned_lessons),
                "sample_count": len(s_idxs),
                "sample_indices": s_idxs,
                "sample_stems": [lessons_data[i]["stem"] for i in s_idxs],
                "total_chars": sum(l["txt"]["chars"] for l in lessons_data),
                "total_words": sum(l["txt"]["words"] for l in lessons_data),
                "avg_words": round(sum(l["txt"]["words"] for l in lessons_data) / n, 1),
                "avg_punct_per_100w": round(sum(l["txt"]["punct_per_100w"] for l in lessons_data) / n, 2),
                "weighted_interp_pct": weighted_interp_pct,
                "mean_interp_pct": mean_interp_pct,
                "long_drift_lessons": sum(1 for l in aligned_lessons if l["align"]["has_long_drift"]),
                "max_consec_i_series": max((l["align"]["max_consec_i"] for l in aligned_lessons), default=0),
                "quote_stitch_lessons": sum(1 for l in lessons_data if l["txt"]["has_quote_stitch"]),
                "llm_leak_lessons": sum(
                    1 for l in lessons_data if (l["txt"]["en_leak_cnt"] + l["txt"]["ar_leak_cnt"]) > 0
                ),
                "whisper_halluc_lessons": sum(1 for l in lessons_data if l["txt"]["whisper_halluc_cnt"] > 0),
                "near_dup_lessons": sum(1 for l in lessons_data if l["txt"]["near_dup_cnt"] > 0),
                "stutter_lessons": sum(1 for l in lessons_data if l["txt"]["stutter_cnt"] > 0),
                "ultra_short_lessons": sum(1 for l in lessons_data if l["txt"]["ultra_short"]),
                "low_punct_lessons": sum(1 for l in lessons_data if l["txt"]["low_punct"]),
                "wall_of_text_lessons": sum(1 for l in lessons_data if l["txt"]["wall_of_text"]),
                "script_noise_lessons": sum(1 for l in lessons_data if l["txt"]["script_noise_cnt"] > 0),
                "timestamp_leak_lessons": sum(1 for l in lessons_data if l["txt"]["timestamp_cnt"] >= 3),
                "latin_burst_lessons": sum(1 for l in lessons_data if l["txt"]["latin_word_cnt"] >= 15),
                "header_leak_lessons": sum(1 for l in lessons_data if l["txt"]["header_leak"]),
                "mid_start_lessons": sum(1 for l in lessons_data if l["txt"]["mid_start"]),
                "worst_drift_examples": sorted(
                    [
                        {
                            "stem": l["stem"],
                            "interp_pct": l["align"]["interp_pct"],
                            "clusters": l["align"]["drift_clusters_12"][:2],
                        }
                        for l in aligned_lessons
                        if l["align"]["has_long_drift"]
                    ],
                    key=lambda z: -z["interp_pct"],
                )[:5],
                "llm_leak_examples": [
                    {"stem": l["stem"], "hits": l["txt"]["llm_leak_samples"]}
                    for l in lessons_data
                    if (l["txt"]["en_leak_cnt"] + l["txt"]["ar_leak_cnt"]) > 0
                ][:5],
                "lessons": lessons_data,
            }
            all_series.append(ser_summary)
            sh_series_list.append(ser_summary)

        sh_tot_l = sum(s["lesson_count"] for s in sh_series_list)
        sh_tot_a = sum(s["aligned_count"] for s in sh_series_list)
        sh_tot_s = sum(s["sample_count"] for s in sh_series_list)
        sheikh_summaries.append({
            "slug": slug,
            "name": sh_name,
            "series_count": len(sh_series_list),
            "lesson_count": sh_tot_l,
            "aligned_count": sh_tot_a,
            "sample_count": sh_tot_s,
            "long_drift_lessons": sum(s["long_drift_lessons"] for s in sh_series_list),
            "quote_stitch_lessons": sum(s["quote_stitch_lessons"] for s in sh_series_list),
            "llm_leak_lessons": sum(s["llm_leak_lessons"] for s in sh_series_list),
            "whisper_halluc_lessons": sum(s["whisper_halluc_lessons"] for s in sh_series_list),
            "near_dup_lessons": sum(s["near_dup_lessons"] for s in sh_series_list),
            "low_punct_lessons": sum(s["low_punct_lessons"] for s in sh_series_list),
            "ultra_short_lessons": sum(s["ultra_short_lessons"] for s in sh_series_list),
            "script_noise_lessons": sum(s["script_noise_lessons"] for s in sh_series_list),
        })

    # Also scan structured khutab JSON archive
    khutab_summary = []
    kidx_path = os.path.join(ROOT, "khutab", "index.json")
    if os.path.exists(kidx_path):
        kidx = json.load(open(kidx_path, encoding="utf-8"))
        by_auth = defaultdict(list)
        for item in kidx.get("items", []):
            by_auth[item["author"]].append(item)
        auth_names = {a["id"]: a["name"] for a in kidx.get("authors", [])}
        for aid, items in by_auth.items():
            items.sort(key=lambda z: z.get("n", 0))
            n = len(items)
            s_idxs = sample_indices(n)
            k_records = []
            for it in items:
                fp = os.path.join(ROOT, "khutab", it["file"])
                if not os.path.exists(fp):
                    continue
                kd = json.load(open(fp, encoding="utf-8"))
                blocks = kd.get("blocks", [])
                full_text = "\n\n".join(b.get("t", "") for b in blocks if b.get("t"))
                # quick temp analysis on full_text
                en_l = len(RE_EN_LEAK.findall(full_text))
                ar_l = len(RE_AR_LEAK.findall(full_text))
                wh_l = len(RE_WHISPER_HALLUC.findall(full_text))
                sn_l = len(RE_SCRIPT_NOISE.findall(full_text))
                nd_l = len(detect_near_dups(full_text))
                empty_b = sum(1 for b in blocks if not (b.get("t") or "").strip())
                k_records.append({
                    "id": it["id"],
                    "file": it["file"],
                    "title": it.get("title", ""),
                    "blocks": len(blocks),
                    "empty_blocks": empty_b,
                    "chars": len(full_text),
                    "llm_leaks": en_l + ar_l,
                    "whisper_halluc": wh_l,
                    "script_noise": sn_l,
                    "near_dups": nd_l,
                })
            khutab_summary.append({
                "author_id": aid,
                "author_name": auth_names.get(aid, aid),
                "count": len(k_records),
                "sample_count": len(s_idxs),
                "sample_indices": s_idxs,
                "sample_ids": [k_records[i]["id"] for i in s_idxs if i < len(k_records)],
                "llm_leak_items": sum(1 for r in k_records if r["llm_leaks"] > 0),
                "whisper_items": sum(1 for r in k_records if r["whisper_halluc"] > 0),
                "script_noise_items": sum(1 for r in k_records if r["script_noise"] > 0),
                "near_dup_items": sum(1 for r in k_records if r["near_dups"] > 0),
                "empty_block_items": sum(1 for r in k_records if r["empty_blocks"] > 0),
                "items": k_records,
            })

    out_full = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "totals": {
            "sheikhs": len(sheikh_summaries),
            "series": len(all_series),
            "lessons": tot_lessons,
            "aligned": tot_aligned,
            "sampled_lessons": sum(s["sample_count"] for s in all_series),
            "khutab_authors": len(khutab_summary),
            "khutab_items": sum(k["count"] for k in khutab_summary),
            "khutab_samples": sum(k["sample_count"] for k in khutab_summary),
        },
        "sheikhs": sheikh_summaries,
        "series": all_series,
        "khutab": khutab_summary,
    }
    full_path = os.path.join(WORK_DIR, "full_scan.json")
    with open(full_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(out_full, f, ensure_ascii=False)
    os.replace(full_path + ".tmp", full_path)

    # Also write compact series-only scan (without per-lesson array) for fast inspection
    compact = dict(out_full)
    compact["series"] = [{k: v for k, v in s.items() if k != "lessons"} for s in all_series]
    compact["khutab"] = [{k: v for k, v in k_item.items() if k != "items"} for k_item in khutab_summary]
    compact_path = os.path.join(WORK_DIR, "series_scan_compact.json")
    with open(compact_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(compact, f, ensure_ascii=False, indent=1)
    os.replace(compact_path + ".tmp", compact_path)

    dt = round(time.time() - t0, 1)
    print(f"SCAN DONE in {dt}s")
    print("TOTALS:", json.dumps(out_full["totals"], ensure_ascii=False))


def cmd_refine_txt():
    t0 = time.time()
    full_path = os.path.join(WORK_DIR, "full_scan.json")
    full = json.load(open(full_path, encoding="utf-8"))
    for ser in full["series"]:
        for les in ser["lessons"]:
            txt_path = os.path.join(ROOT, les["rel_path"])
            les["txt"] = analyze_txt(txt_path)
        ldata = ser["lessons"]
        ser["near_dup_lessons"] = sum(1 for l in ldata if l["txt"]["near_dup_cnt"] > 0)
        ser["stutter_lessons"] = sum(1 for l in ldata if l["txt"]["stutter_cnt"] > 0)
    by_slug = defaultdict(list)
    for ser in full["series"]:
        by_slug[ser["sheikh_slug"]].append(ser)
    for sh in full["sheikhs"]:
        sh["near_dup_lessons"] = sum(s["near_dup_lessons"] for s in by_slug[sh["slug"]])
    with open(full_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(full, f, ensure_ascii=False)
    os.replace(full_path + ".tmp", full_path)
    compact = dict(full)
    compact["series"] = [{k: v for k, v in s.items() if k != "lessons"} for s in full["series"]]
    compact["khutab"] = [{k: v for k, v in k_item.items() if k != "items"} for k_item in full.get("khutab", [])]
    compact_path = os.path.join(WORK_DIR, "series_scan_compact.json")
    with open(compact_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(compact, f, ensure_ascii=False, indent=1)
    os.replace(compact_path + ".tmp", compact_path)
    print(f"REFINE DONE in {round(time.time()-t0, 1)}s | near_dup_14={sum(s['near_dup_lessons'] for s in full['series'])} | stutter_5={sum(s['stutter_lessons'] for s in full['series'])}")


def extract_excerpt(text: str, win: int = 580) -> str:
    s = text.strip()
    n = len(s)
    if n <= win * 3 + 200:
        return s
    p1 = s[:win].rstrip()
    mid = n // 2
    p2 = s[max(0, mid - win // 2) : min(n, mid + win // 2)].strip()
    p3 = s[-win:].lstrip()
    return f"[بداية] {p1}\n[وسط] {p2}\n[نهاية] {p3}"


def cmd_build_packets(max_samples_per_batch: int = 38):
    os.makedirs(PACKETS_DIR, exist_ok=True)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    full = json.load(open(os.path.join(WORK_DIR, "full_scan.json"), encoding="utf-8"))

    # Group series into balanced batches (keeping series intact, preferably same sheikh per batch)
    batches = []
    cur_batch = []
    cur_samples = 0
    cur_sheikhs = []

    for ser in full["series"]:
        sc = ser["sample_count"]
        if cur_batch and (cur_samples + sc > max_samples_per_batch):
            batches.append((cur_batch, cur_samples, list(dict.fromkeys(cur_sheikhs))))
            cur_batch = []
            cur_samples = 0
            cur_sheikhs = []
        cur_batch.append(ser)
        cur_samples += sc
        cur_sheikhs.append(ser["sheikh_slug"])
    if cur_batch:
        batches.append((cur_batch, cur_samples, list(dict.fromkeys(cur_sheikhs))))

    manifest = []
    for b_idx, (ser_list, s_cnt, slugs) in enumerate(batches, 1):
        bid = f"batch_{b_idx:02d}"
        p_path = os.path.join(PACKETS_DIR, f"{bid}.md")
        lines = [
            f"# حزمة تدقيق عينات المفرّغات — {bid}",
            f"عدد السلاسل: {len(ser_list)} | إجمالي العينات: {s_cnt} | المشايخ: {', '.join(slugs)}",
            "",
        ]
        series_ids = []
        for ser in ser_list:
            sid = ser["series_id"]
            series_ids.append(sid)
            interp_str = f"{ser['weighted_interp_pct']}%" if ser["weighted_interp_pct"] is not None else "غير محاذى"
            lines.append(f"## SERIES: {sid} | {ser['sheikh_name']} — {ser['title']}")
            lines.append(
                f"إحصاءات آلية (100% من السلسلة): دروس={ser['lesson_count']} | محاذى={ser['aligned_count']} | "
                f"مستوفى={interp_str} | انحراف≥12={ser['long_drift_lessons']} | خياطة_اقتباس={ser['quote_stitch_lessons']} | "
                f"تلوث_نموذج={ser['llm_leak_lessons']} | هلوسة={ser['whisper_halluc_lessons']} | "
                f"تكرار={ser['near_dup_lessons']} | ترقيم/100ك={ser['avg_punct_per_100w']} | "
                f"قصير_جداً={ser['ultra_short_lessons']} | ضوضاء_رموز={ser['script_noise_lessons']}"
            )
            lines.append(f"عدد العينات المطلوب تقييمها: {ser['sample_count']}")
            lines.append("")
            for idx in ser["sample_indices"]:
                les = ser["lessons"][idx]
                txt_path = os.path.join(ROOT, les["rel_path"])
                raw = open(txt_path, encoding="utf-8", errors="replace").read()
                t = les["txt"]
                a = les["align"]
                a_str = f"interp={a['interp_pct']}% clusters12={len(a['drift_clusters_12'])}" if (a and "interp_pct" in a) else "unaligned"
                flags = []
                if t["has_quote_stitch"]:
                    flags.append("QUOTE_STITCH")
                if t["en_leak_cnt"] + t["ar_leak_cnt"] > 0:
                    flags.append("LLM_LEAK")
                if t["whisper_halluc_cnt"] > 0:
                    flags.append("WHISPER_HALLUC")
                if t["near_dup_cnt"] > 0:
                    flags.append(f"DUP({t['near_dup_cnt']})")
                if t["stutter_cnt"] > 0:
                    flags.append(f"STUTTER({t['stutter_cnt']})")
                if t["low_punct"]:
                    flags.append("LOW_PUNCT")
                if t["ultra_short"]:
                    flags.append("ULTRA_SHORT")
                if t["script_noise_cnt"] > 0:
                    flags.append(f"SCRIPT_NOISE({t['script_noise_cnt']})")
                if t["latin_word_cnt"] >= 15:
                    flags.append(f"LATIN({t['latin_word_cnt']})")
                flag_str = ",".join(flags) if flags else "CLEAN_AUTO"
                lines.append(f"### SAMPLE [{idx + 1}/{ser['lesson_count']}] {les['stem']} | w={t['words']} | p/100w={t['punct_per_100w']} | {a_str} | flags={flag_str}")
                lines.append(extract_excerpt(raw, win=580))
                if a and a.get("drift_clusters_12"):
                    c0 = a["drift_clusters_12"][0]
                    lines.append(f"[بؤرة رادار {c0['start_s']}-{c0['end_s']}s ({c0['i_words']} كلمة i)]: {c0['snippet']}")
                lines.append("")

        content = "\n".join(lines)
        with open(p_path, "w", encoding="utf-8") as f:
            f.write(content)
        manifest.append({
            "batch_id": bid,
            "kind": "series",
            "packet_path": p_path,
            "result_path": os.path.join(RESULTS_DIR, f"{bid}.json"),
            "bytes": len(content.encode("utf-8")),
            "lines": len(lines),
            "series_count": len(ser_list),
            "sample_count": s_cnt,
            "series_ids": series_ids,
            "sheikhs": slugs,
        })

    # Add 1 extra batch for structured khutab JSON archive (5 authors, ~25 samples)
    k_bid = f"batch_{len(batches) + 1:02d}_khutab"
    kp_path = os.path.join(PACKETS_DIR, f"{k_bid}.md")
    klines = [f"# حزمة تدقيق أرشيف خطب الجمعة المهيكل — {k_bid}", ""]
    k_ids = []
    k_tot_samples = 0
    for kh in full.get("khutab", []):
        kid = f"khutab/{kh['author_id']}"
        k_ids.append(kid)
        k_tot_samples += kh["sample_count"]
        klines.append(f"## SERIES: {kid} | {kh['author_name']} — أرشيف خطب الجمعة المهيكل")
        klines.append(
            f"إحصاءات آلية: خطب={kh['count']} | تلوث={kh['llm_leak_items']} | هلوسة={kh['whisper_items']} | تكرار={kh['near_dup_items']} | رموز_غريبة={kh['script_noise_items']}"
        )
        klines.append(f"عدد العينات المطلوب تقييمها: {kh['sample_count']}")
        klines.append("")
        for idx in kh["sample_indices"]:
            if idx >= len(kh["items"]):
                continue
            it = kh["items"][idx]
            kd = json.load(open(os.path.join(ROOT, "khutab", it["file"]), encoding="utf-8"))
            full_t = "\n\n".join(
                (f"[{b.get('h', '')}] " if b.get("h") else "") + b.get("t", "")
                for b in kd.get("blocks", [])
            )
            klines.append(f"### SAMPLE [{idx + 1}/{kh['count']}] {it['id']} | title={it['title']}")
            klines.append(extract_excerpt(full_t, win=550))
            klines.append("")

    kcontent = "\n".join(klines)
    with open(kp_path, "w", encoding="utf-8") as f:
        f.write(kcontent)
    manifest.append({
        "batch_id": k_bid,
        "kind": "khutab",
        "packet_path": kp_path,
        "result_path": os.path.join(RESULTS_DIR, f"{k_bid}.json"),
        "bytes": len(kcontent.encode("utf-8")),
        "lines": len(klines),
        "series_count": len(k_ids),
        "sample_count": k_tot_samples,
        "series_ids": k_ids,
        "sheikhs": ["khutab"],
    })

    m_path = os.path.join(WORK_DIR, "batches_manifest.json")
    with open(m_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"BUILT {len(manifest)} BATCHES")
    print(
        f"MAX BYTES: {max(b['bytes'] for b in manifest)} | MAX LINES: {max(b['lines'] for b in manifest)} | "
        f"TOTAL SERIES: {sum(b['series_count'] for b in manifest)} | TOTAL SAMPLES: {sum(b['sample_count'] for b in manifest)}"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["scan", "refine-txt", "build-packets"])
    ap.add_argument("--max-samples", type=int, default=38)
    ns = ap.parse_args()
    if ns.cmd == "scan":
        cmd_scan()
    elif ns.cmd == "refine-txt":
        cmd_refine_txt()
    elif ns.cmd == "build-packets":
        cmd_build_packets(ns.max_samples)
