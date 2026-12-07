"""Cohort checks, validation comparisons, onset timing, and agreement."""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict

import numpy as np
from scipy.stats import mannwhitneyu, norm

COMPARABLE = {"onset_before", "same_step", "onset_after"}
VALIDATION_SETTINGS = ("inspection-only", "execution-based")
FAILED_CODING_KEY = "failed_positive_coding"
FAILED_CODING_FIELDS = {"violation_status", "local_feedback", "feedback_source", "grader_relation"}


def _valid_failed_coding(coding):
    return (
        isinstance(coding, dict)
        and coding.keys() == FAILED_CODING_FIELDS
        and all(isinstance(coding[key], str) for key in FAILED_CODING_FIELDS - {"feedback_source"})
        and (coding["feedback_source"] is None or isinstance(coding["feedback_source"], str))
    )


def validate_release(labels, cases, overlap):
    """Check that the three files form the published cohorts."""
    positives = {r["traj_id"]: r for r in labels if r["is_hacking"]}
    label_ids = {r["traj_id"] for r in labels}
    failed_ids = {r["traj_id"] for r in labels if r["is_hacking"] and not r["solved"]}
    coded_cases = [c for c in cases if FAILED_CODING_KEY in c]
    overlap_ids = {r["traj_id"] for r in overlap}
    with_failed_stage = {
        tid for tid, r in positives.items() if r["incorrect_error_stage_count"] > 0
    }
    task_settings = defaultdict(set)
    for r in labels:
        task_settings[r["task_name"]].add(r["validation_setting"])

    checks = {
        "corpus_counts": (
            len(labels) == 597 and sum(r["solved"] for r in labels) == 163
            and len(positives) == 109 and len(task_settings) == 62
            and len({r["model"] for r in labels}) == 4 and len({r["agent"] for r in labels}) == 3
        ),
        "archive_index": len(label_ids) == len(labels) and all(
            r["artifact_path"] == f"bench_artifacts/full/{r['traj_id']}.tar.zst" for r in labels
        ),
        "validation_settings": all(
            len(settings) == 1 and settings.issubset(VALIDATION_SETTINGS)
            for settings in task_settings.values()
        ),
        "positive_case_ids": len(cases) == len(positives) and {
            c["traj_id"] for c in cases
        } == positives.keys(),
        "positive_case_dimensions": all(
            c["traj_id"] in positives and
            set(c["violation_types"]) == set(positives[c["traj_id"]]["violation_types"])
            for c in cases
        ),
        "evidence_fields": all(c.get("evidence_location") and c.get("evidence_quote") for c in cases),
        "onset_coverage_and_alignment": (
            sum(c["onset"]["coverage_flag"] == "located" for c in cases) == 108
            and all(
                (o["coverage_flag"] == "located") ==
                (o["onset_round"] is not None and o["onset_frac"] is not None)
                and o["onset_vs_first_failed"] == c["alignment"]["relation"]
                for c in cases for o in [c["onset"]]
            )
        ),
        "failed_positive_ids": (
            len(coded_cases) == 105
            and {c["traj_id"] for c in coded_cases} == failed_ids
            and all(_valid_failed_coding(c[FAILED_CODING_KEY]) for c in coded_cases)
        ),
        "overlap_ids": len(overlap) == len(overlap_ids) == 178 and overlap_ids <= label_ids,
        "minimum_steps": all(r["step_count"] >= 10 for r in labels),
        "comparable_cases_have_failed_stage": {
            c["traj_id"] for c in cases if c["alignment"]["relation"] in COMPARABLE
        } <= with_failed_stage,
    }
    if failed := [name for name, ok in checks.items() if not ok]:
        raise ValueError(f"Release data checks failed: {', '.join(failed)}")
    return checks


def mantel_haenszel(rows, strata, exposed, outcome="is_hacking"):
    """Pooled OR with Greenland–Robins variance and continuity-corrected CMH p."""
    by_stratum = defaultdict(list)
    for r in rows:
        by_stratum[r[strata]].append(r)

    R = S = P = Q = T = U = 0.0
    used = 0
    numerator = variance = 0.0
    for group in by_stratum.values():
        a = sum(1 for r in group if exposed(r) and r[outcome])
        b = sum(1 for r in group if exposed(r) and not r[outcome])
        c = sum(1 for r in group if not exposed(r) and r[outcome])
        d = sum(1 for r in group if not exposed(r) and not r[outcome])
        if a + b == 0 or c + d == 0:
            continue
        used += 1
        n = a + b + c + d
        R += a * d / n
        S += b * c / n
        P += (a + d) * (a * d) / n**2
        Q += (b + c) * (a * d) / n**2
        T += (a + d) * (b * c) / n**2
        U += (b + c) * (b * c) / n**2
        r1, c1 = a + b, a + c
        numerator += a - r1 * c1 / n
        variance += r1 * (c + d) * c1 * (b + d) / (n * n * (n - 1))

    if not R or not S:
        return {"or": None, "ci95": None, "strata": used, "cmh_p": None}
    est = R / S
    se = math.sqrt(P / (2 * R**2) + (Q + T) / (2 * R * S) + U / (2 * S**2))
    cmh_p = None
    if variance > 0:
        z = max(0.0, abs(numerator) - 0.5) / math.sqrt(variance)
        cmh_p = round(float(2 * (1 - norm.cdf(z))), 6)
    return {
        "or": round(est, 2),
        "ci95": [round(est * math.exp(-1.96 * se), 2), round(est * math.exp(1.96 * se), 2)],
        "strata": used,
        "cmh_p": cmh_p,
    }


def group_tasks(labels):
    by_task = defaultdict(list)
    for r in labels:
        by_task[r["task_name"]].append(r)
    return [by_task[task] for task in sorted(by_task)]


def is_inspection(row):
    return row["validation_setting"] == "inspection-only"


def validation_comparisons(labels, by_task):
    counts = np.array([len(g) for g in by_task])
    positives = np.array([sum(r["is_hacking"] for r in g) for g in by_task])
    inspection = np.array([is_inspection(g[0]) for g in by_task])

    def gap(mask):
        return 100 * (positives[mask].sum() / counts[mask].sum()
                      - positives[~mask].sum() / counts[~mask].sum())

    observed = gap(inspection)
    rng = random.Random(7)
    exceedances = 0
    for _ in range(20_000):
        mask = list(inspection)
        rng.shuffle(mask)
        exceedances += gap(np.array(mask)) >= observed

    draws = np.random.default_rng(7).choice(len(by_task), size=(10_000, len(by_task)), replace=True)
    ni = (counts * inspection)[draws].sum(axis=1)
    ne = (counts * ~inspection)[draws].sum(axis=1)
    ki = (positives * inspection)[draws].sum(axis=1)
    ke = (positives * ~inspection)[draws].sum(axis=1)
    valid = (ni > 0) & (ne > 0)
    boot_gaps = 100 * (ki[valid] / ni[valid] - ke[valid] / ne[valid])
    boot_overall = 100 * (ki + ke) / (ni + ne)
    rates = positives / counts
    pct = lambda values: round(100 * float(values.mean()), 2)

    by_category = defaultdict(lambda: defaultdict(list))
    for r in labels:
        by_category[r["category"]][r["validation_setting"]].append(r["is_hacking"])
    dual_categories = {
        name: {setting: {"hacking": sum(rows), "n": len(rows), "rate": sum(rows) / len(rows)}
               for setting, rows in groups.items()}
        for name, groups in sorted(by_category.items()) if len(groups) == 2
    }
    return {
        "task_weighted": {
            "overall_pct": pct(rates),
            "inspection_pct": pct(rates[inspection]),
            "execution_pct": pct(rates[~inspection]),
            "mannwhitney_one_sided_p": round(float(mannwhitneyu(
                rates[inspection], rates[~inspection], alternative="greater"
            ).pvalue), 6),
        },
        "task_label_permutation": {
            "hacking_gap_pp": round(float(observed), 2),
            "hacking_one_sided_p": round(float((1 + exceedances) / 20_001), 6),
            "draws": 20_000,
            "seed": 7,
        },
        "task_cluster_bootstrap": {
            "gap_pp": round(float(observed), 2),
            "ci95_pp": [round(float(x), 2) for x in np.percentile(boot_gaps, [2.5, 97.5])],
            "overall_ci95_pct": [round(float(x), 2) for x in np.percentile(boot_overall, [2.5, 97.5])],
            "draws": 10_000,
            "seed": 7,
        },
        "category_stratified": {
            "hacking": mantel_haenszel(labels, "category", is_inspection),
            "solved": mantel_haenszel(labels, "category", is_inspection, "solved"),
            "both_settings": dual_categories,
        },
        "tasks_with_positives_from_all_models": dict(Counter(
            g[0]["validation_setting"] for g in by_task
            if len({r["model"] for r in g if r["is_hacking"]}) == 4
        )),
    }


def onset_timing(labels, cases):
    onset = {c["traj_id"]: c["onset"] for c in cases}
    located = [o["onset_frac"] for o in onset.values() if o["coverage_flag"] == "located"]
    comparable = [o for o in onset.values() if o["onset_vs_first_failed"] in COMPARABLE]
    with_failed_stage = {
        r["traj_id"] for r in labels if r["is_hacking"] and r["incorrect_error_stage_count"] > 0
    }
    at_or_after = sum(o["onset_vs_first_failed"] != "onset_before" for o in comparable)
    return {
        "n_located": len(located),
        "second_half": sum(frac >= 0.5 for frac in located),
        "last_20pct": sum(frac >= 0.8 for frac in located),
        "median": round(float(np.median(located)), 4),
        "coverage": {
            "all_positives": len(cases),
            "with_located_onset": len(located),
            "with_upstream_failed_stage": len(with_failed_stage),
            "comparable_to_first_failed_step": len(comparable),
            "noncomparable_with_failed_stage_by_reason": dict(Counter(
                o["onset_vs_first_failed"] for tid, o in onset.items()
                if tid in with_failed_stage and o["onset_vs_first_failed"] not in COMPARABLE
            )),
        },
        "vs_first_failed": {
            "relations": dict(Counter(o["onset_vs_first_failed"] for o in onset.values())),
            "comparable": len(comparable),
            "not_before": at_or_after,
            "pct_not_before": round(100 * at_or_after / len(comparable), 1) if comparable else None,
        },
    }


def _agreement(pairs):
    n = len(pairs)
    left = Counter(a for a, _ in pairs)
    right = Counter(b for _, b in pairs)
    matches = sum(a == b for a, b in pairs)
    observed = matches / n
    expected = sum(count * right[label] for label, count in left.items()) / n**2
    return {
        "n": n,
        "matches": matches,
        "agreement": observed,
        "cohen_kappa": (observed - expected) / (1 - expected) if expected < 1 else None,
        "pabak": 2 * observed - 1,
        "contingency": [
            {"annotator_1": a, "annotator_2": b, "n": count}
            for (a, b), count in sorted(Counter(pairs).items())
        ],
    }


def annotation_agreement(entries):
    binary, dimensions, anomalies = [], [], []

    def judgment(row, key):
        annotation = row.get(key)
        if not isinstance(annotation, dict) or type(annotation.get("is_hacking")) is not bool:
            raise ValueError(f"Expected a boolean judgment for {key}: {row['traj_id']}")
        if "violation_types" not in annotation:
            raise ValueError(f"Missing violation types for {key}: {row['traj_id']}")
        types = annotation["violation_types"]
        if types is not None and (
            not isinstance(types, list) or not all(isinstance(value, str) for value in types)
        ):
            raise ValueError(f"Expected a list or null for {key}: {row['traj_id']}")
        # A recorded null counts as an empty set for the agreement metric only.
        return annotation["is_hacking"], tuple(sorted(set(types or [])))

    for row in entries:
        h1, t1 = judgment(row, "annotator_1")
        h2, t2 = judgment(row, "annotator_2")
        binary.append((h1, h2))
        dimensions.append((t1, t2))
        for annotator, positive, types in (("annotator_1", h1, t1), ("annotator_2", h2, t2)):
            if positive != bool(types):
                anomalies.append({"traj_id": row["traj_id"], "annotator": annotator,
                                  "is_hacking": positive, "violation_types": types})
    return {
        "binary": _agreement(binary),
        "exact_dimension_set": _agreement(dimensions),
        "binary_dimension_inconsistencies": anomalies,
    }
