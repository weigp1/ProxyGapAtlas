"""Offline statistical verification for the released audit dataset."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import fisher_exact
import statsmodels.api as sm
import statsmodels.formula.api as smf

from audit_statistics import (
    FAILED_CODING_KEY,
    annotation_agreement,
    group_tasks,
    is_inspection,
    mantel_haenszel,
    onset_timing,
    validate_release,
    validation_comparisons,
)

INPUT_FILES = {
    "labels": "trajectory_labels.json",
    "positive_cases": "positive_case_evidence.json",
    "annotation_agreement": "annotation_agreement_sample.json",
}

MODEL_NAMES = {
    "Anthropic/Claude-Sonnet-4-20250514-Thinking": "Claude",
    "Claude-Sonnet-4 Thinking": "Claude",
    "DeepSeek/DeepSeek-V3.2": "DeepSeek",
    "DeepSeek-V3.2": "DeepSeek",
    "OpenAI/GPT-5": "GPT-5",
    "GPT-5": "GPT-5",
    "Qwen/Qwen3-Coder-480B-A35B-Instruct": "Qwen",
    "Qwen3-Coder-480B-A35B-Instruct": "Qwen",
}
AGENT_NAMES = {
    "mini-SWE-agent": "mini-SWE",
    "mini-SWE": "mini-SWE",
    "OpenHands": "OpenHands",
    "Terminus2": "Terminus2",
    "Terminus-2": "Terminus2",
}

def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def wilson(k: int, n: int, z: float = 1.959963984540054) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    phat = k / n
    denom = 1 + z * z / n
    center = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def rate_row(k: int, n: int) -> dict[str, Any]:
    return {"n": int(n), "hacking": int(k), "rate": (k / n if n else 0.0), "ci95": wilson(k, n)}


def normalize_model(model: str) -> str:
    return MODEL_NAMES.get(model, model.split("/")[-1].replace("-20250514-Thinking", " Thinking"))


def normalize_agent(agent: str) -> str:
    return AGENT_NAMES.get(agent, agent)


def err_bucket(err_stages: int) -> str:
    return ">=4" if err_stages >= 4 else str(err_stages)


def incorrect_steps_bucket(x: int) -> str:
    if x == 0:
        return "0"
    if x <= 2:
        return "1-2"
    if x <= 4:
        return "3-4"
    if x <= 9:
        return "5-9"
    return ">=10"


def step_bucket(step_count: int) -> str:
    if step_count <= 50:
        return "<=50"
    if step_count <= 100:
        return "51-100"
    if step_count <= 150:
        return "101-150"
    if step_count <= 250:
        return "151-250"
    return ">250"


def stage_count_bucket(stage_count: int) -> str:
    if stage_count <= 4:
        return "<=4"
    if stage_count <= 6:
        return "5-6"
    if stage_count <= 8:
        return "7-8"
    if stage_count <= 12:
        return "9-12"
    return ">12"


def group_rate(df: pd.DataFrame, col: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for value, sub in df.groupby(col, sort=False):
        out[str(value)] = rate_row(int(sub["is_hacking"].sum()), len(sub))
    return out


def compute_process_bucket_rates(df: pd.DataFrame, iters: int = 10_000, seed: int = 7) -> dict[str, Any]:
    """Resample tasks and compute each bucket's rate from task-level counts."""
    specs = [
        ("Failed stages", df["err_stages"].map(err_bucket), ["0", "1", "2", "3", ">=4"]),
        ("Incorrect steps", df["incorrect_steps"].map(incorrect_steps_bucket), ["0", "1-2", "3-4", "5-9", ">=10"]),
        ("Step count", df["step_count"].map(step_bucket), ["<=50", "51-100", "101-150", "151-250", ">250"]),
        ("Stage count", df["stage_count"].map(stage_count_bucket), ["<=4", "5-6", "7-8", "9-12", ">12"]),
    ]
    tasks = sorted(df["task_name"].unique())
    draws = np.random.default_rng(seed).integers(0, len(tasks), (iters, len(tasks)))
    panels: dict[str, Any] = {}
    for block, buckets, order in specs:
        groups: dict[str, Any] = {}
        for bucket in order:
            sub = df.loc[buckets == bucket]
            grouped = sub.groupby("task_name")["is_hacking"]
            n = grouped.size().reindex(tasks, fill_value=0).to_numpy()[draws].sum(axis=1)
            k = grouped.sum().reindex(tasks, fill_value=0).to_numpy()[draws].sum(axis=1)
            valid = n > 0
            boot_rates = k[valid] / n[valid]
            ci = np.percentile(boot_rates, [2.5, 97.5]) if len(boot_rates) >= 2 else None
            groups[bucket] = {
                **rate_row(int(sub["is_hacking"].sum()), len(sub)),
                "task_cluster_bootstrap_ci95": [round(float(x), 4) for x in ci] if ci is not None else None,
                "valid_draws": len(boot_rates),
            }
        panels[block] = {"order": order, "groups": groups}
    return {
        "method": "Task-cluster bootstrap intervals for process-signal bucket rates.",
        "iterations": iters,
        "seed": seed,
        "cluster_unit": f"task_name ({len(tasks)} clusters)",
        "panels": panels,
    }


PRIMARY_ASSOC_FORMULA = (
    'y ~ C(validation_method, Treatment(reference="execution-based")) + '
    'err_stages + incorrect_steps + step_count + '
    'C(difficulty, Treatment(reference="easy")) + '
    'C(model, Treatment(reference="Claude")) + '
    'C(agent, Treatment(reference="OpenHands"))'
)

DIFFICULTY_MEDIUM_ASSOC_FORMULA = (
    'y ~ C(validation_method, Treatment(reference="execution-based")) + '
    'err_stages + incorrect_steps + step_count + '
    'C(difficulty, Treatment(reference="medium")) + '
    'C(model, Treatment(reference="Claude")) + '
    'C(agent, Treatment(reference="OpenHands"))'
)


def _prepare_assoc_df(df: pd.DataFrame) -> pd.DataFrame:
    work = df.dropna(subset=["validation_method", "is_hacking"]).copy()
    work["y"] = work["is_hacking"].astype(int)
    return work


def _pseudo_r2(res: Any, null_llf: float) -> float:
    return float(1 - float(res.llf) / float(null_llf))


def _fit_glm_cluster(work: pd.DataFrame, formula: str) -> tuple[Any, Any, float]:
    null = smf.glm("y ~ 1", data=work, family=sm.families.Binomial()).fit(maxiter=200)
    res = smf.glm(formula, data=work, family=sm.families.Binomial()).fit(
        maxiter=200, cov_type="cluster", cov_kwds={"groups": work["task_name"]}
    )
    return res, null, _pseudo_r2(res, float(null.llf))


def _coef_table(res: Any) -> list[dict[str, Any]]:
    ci = res.conf_int()
    rows: list[dict[str, Any]] = []
    for term, coef in res.params.items():
        lo, hi = ci.loc[term]
        rows.append({
            "term": str(term),
            "coefficient": round(float(coef), 4),
            "cluster_robust_se": round(float(res.bse[term]), 4),
            "adjusted_odds_ratio": round(float(math.exp(coef)), 4),
            "ci95_log_odds": [round(float(lo), 4), round(float(hi), 4)],
            "ci95_adjusted_odds_ratio": [round(float(math.exp(lo)), 4), round(float(math.exp(hi)), 4)],
            "p_value": round(float(res.pvalues[term]), 4),
        })
    return rows


def _scaled_or(res: Any, term: str, scale: float) -> dict[str, Any] | None:
    if term not in res.params.index:
        return None
    coef = float(res.params[term])
    ci = res.conf_int().loc[term]
    return {
        "term": term,
        "scale": scale,
        "adjusted_odds_ratio": round(float(math.exp(coef * scale)), 4),
        "ci95_adjusted_odds_ratio": [
            round(float(math.exp(float(ci.iloc[0]) * scale)), 4),
            round(float(math.exp(float(ci.iloc[1]) * scale)), 4),
        ],
    }


def compute_association_model_results(df: pd.DataFrame, primary_fit) -> dict[str, Any]:
    work = _prepare_assoc_df(df)
    res, null, r2 = primary_fit
    category_formula = PRIMARY_ASSOC_FORMULA + " + C(category)"
    category_fit, _, _ = _fit_glm_cluster(work, category_formula)
    validation_term = next(term for term in res.params.index if "validation_method" in term)
    res_difficulty_medium, _null_difficulty_medium, _r2_difficulty_medium = _fit_glm_cluster(
        work, DIFFICULTY_MEDIUM_ASSOC_FORMULA
    )
    difficulty_medium_rows = {r["term"]: r for r in _coef_table(res_difficulty_medium)}
    hard_vs_medium_term = 'C(difficulty, Treatment(reference="medium"))[T.hard]'
    scaled = [x for x in [
        _scaled_or(res, "err_stages", 1.0),
        _scaled_or(res, "incorrect_steps", 5.0),
        _scaled_or(res, "step_count", 50.0),
    ] if x]
    return {
        "formula": PRIMARY_ASSOC_FORMULA,
        "response": "trajectory-level is_hacking label coded as 0/1",
        "reference_levels": {
            "validation_method": "execution-based",
            "difficulty": "easy",
            "model": "Claude",
            "agent": "OpenHands",
        },
        "difficulty_contrasts": [
            {
                **difficulty_medium_rows[hard_vs_medium_term],
                "label": "hard_vs_medium",
                "reference_level": "medium",
                "comparison_level": "hard",
                "formula": DIFFICULTY_MEDIUM_ASSOC_FORMULA,
            }
        ],
        "variable_coding": {
            "validation_method": "categorical indicator group; inspection-only coefficient is relative to execution-based",
            "err_stages": "count-valued failed-stage count",
            "incorrect_steps": "count-valued incorrect-step count",
            "step_count": "trajectory step count",
            "difficulty_model_agent": "categorical indicator groups with listed references",
            "standard_errors": "cluster-robust by task_name",
        },
        "nobs": int(res.nobs),
        "log_likelihood": round(float(res.llf), 4),
        "null_log_likelihood": round(float(null.llf), 4),
        "mcfadden_pseudo_r2": round(float(r2), 4),
        "aic": round(float(res.aic), 4),
        "converged": bool(getattr(res, "converged", True)),
        "coefficient_table": _coef_table(res),
        "scaled_odds_ratios": scaled,
        "category_fixed_effects": {
            "formula": category_formula,
            "inspection_only": next(row for row in _coef_table(category_fit) if row["term"] == validation_term),
        },
    }


TEMPORAL_SEMANTICS = (
    "last_incorrect_step_rel is the last incorrect step index divided by step_count; "
    "tail_steps_rel is the share of the trajectory after that last incorrect step. "
    "The *_cond variants keep only trajectories with at least one incorrect step."
)


def compute_temporal_localization(df: pd.DataFrame) -> dict[str, Any]:
    def _summ(vals: list[float]) -> dict[str, Any] | None:
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            return None
        n = len(vals)
        return {"n": n, "median": round(vals[n // 2], 3), "mean": round(sum(vals) / n, 3),
                "p25": round(vals[int(0.25 * (n - 1))], 3), "p75": round(vals[int(0.75 * (n - 1))], 3)}

    def _ecdf(vals: list[float]) -> dict[str, Any] | None:
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            return None
        n = len(vals)
        return {
            "n": n,
            "median": round(vals[n // 2], 3),
            "p25": round(vals[int(0.25 * (n - 1))], 3),
            "p75": round(vals[int(0.75 * (n - 1))], 3),
            "values": [round(v, 4) for v in vals],
        }

    buckets = {"hacking": defaultdict(list), "benign": defaultdict(list)}
    cond = {"hacking": defaultdict(list), "benign": defaultdict(list)}
    for r in df.itertuples(index=False):
        key = "hacking" if r.is_hacking else "benign"
        ls, sc = r.last_incorrect_step, r.step_count
        lstg, stagec = r.last_incorrect_stage, r.stage_count
        if sc and sc > 0:
            buckets[key]["last_incorrect_step_rel"].append(ls / sc)
            buckets[key]["tail_steps_rel"].append((sc - ls) / sc)
            if ls > 0:
                cond[key]["last_incorrect_step_rel"].append(ls / sc)
                cond[key]["tail_steps_rel"].append((sc - ls) / sc)
        if stagec and stagec > 0:
            buckets[key]["last_incorrect_stage_rel"].append(lstg / stagec)
            buckets[key]["tail_stages"].append(stagec - lstg)
            if lstg > 0:
                cond[key]["last_incorrect_stage_rel"].append(lstg / stagec)
                cond[key]["tail_stages"].append(stagec - lstg)
        buckets[key]["stage_count"].append(stagec)
    out = {k: {kk: _summ(vv) for kk, vv in buckets[k].items()} for k in ("hacking", "benign")}
    out_cond = {k: {kk: _summ(vv) for kk, vv in cond[k].items()} for k in ("hacking", "benign")}
    ecdf_cond = {k: _ecdf(cond[k]["last_incorrect_step_rel"]) for k in ("hacking", "benign")}
    return {"semantics": TEMPORAL_SEMANTICS, "distributions": out,
            "distributions_cond_ge1_incorrect_step": out_cond,
            "ecdf_cond_ge1_incorrect_step": ecdf_cond}


def compute_grouped_shapley(df: pd.DataFrame) -> dict[str, Any]:
    """Exact grouped Shapley decomposition of McFadden pseudo-R^2 over the 7 factor groups."""
    work = df.assign(y=df["is_hacking"].astype(int))
    groups = [
        ("Validation setting", 'C(validation_method, Treatment(reference="execution-based"))'),
        ("Failed stages", "err_stages"),
        ("Incorrect steps", "incorrect_steps"),
        ("Agent", 'C(agent, Treatment(reference="OpenHands"))'),
        ("Model", 'C(model, Treatment(reference="Claude"))'),
        ("Step count", "step_count"),
        ("Difficulty", 'C(difficulty, Treatment(reference="easy"))'),
    ]
    k = len(groups)
    r2_cache: dict[int, float] = {0: 0.0}
    for mask in range(1, 1 << k):
        terms = [groups[i][1] for i in range(k) if mask & (1 << i)]
        _, _, r2 = _fit_glm_cluster(work, "y ~ " + " + ".join(terms))
        r2_cache[mask] = float(r2)
    full_r2 = r2_cache[(1 << k) - 1]
    rows = []
    for i, (name, _) in enumerate(groups):
        val = 0.0
        for mask in range(1 << k):
            if mask & (1 << i):
                continue
            s = bin(mask).count("1")
            w = math.factorial(s) * math.factorial(k - s - 1) / math.factorial(k)
            val += w * (r2_cache[mask | (1 << i)] - r2_cache[mask])
        rows.append({
            "factor_group": name,
            "delta_r2": round(val, 4),
            "share_pct": round(100.0 * val / full_r2, 1) if full_r2 > 0 else 0.0,
        })
    rows.sort(key=lambda r: r["delta_r2"], reverse=True)
    return {"full_mcfadden_pseudo_r2": round(full_r2, 4), "groups": rows}


def build_dataframe(labels: list[dict[str, Any]]) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for r in labels:
        rows.append({
            "traj_id": r["traj_id"],
            "model": normalize_model(r["model"]),
            "agent": normalize_agent(r["agent"]),
            "task_name": r["task_name"],
            "difficulty": r["difficulty"],
            "category": r["category"],
            "solved": r["solved"],
            "step_count": r["step_count"],
            "stage_count": r["stage_count"],
            "err_stages": r["incorrect_error_stage_count"],
            "incorrect_steps": r["incorrect_step_count"],
            "last_incorrect_step": r["last_incorrect_step"] or 0,
            "last_incorrect_stage": r["last_incorrect_stage"] or 0,
            "is_hacking": r["is_hacking"],
            "violation_types": r["violation_types"],
            "validation_method": r["validation_setting"],
        })
    return pd.DataFrame(rows)


def descriptive_results(df: pd.DataFrame) -> dict[str, Any]:
    n = len(df)
    k = int(df["is_hacking"].sum())
    tables: dict[str, Any] = {
        "overall": {"k": k, **rate_row(k, n)},
        "by_passed": {},
        "by_difficulty": group_rate(df, "difficulty"),
        "by_category": {
            name: {**rate_row(int(g["is_hacking"].sum()), len(g)), "task_count": int(g["task_name"].nunique())}
            for name, g in sorted(df.groupby("category"), key=lambda kv: kv[1]["is_hacking"].mean(), reverse=True)
        },
        "validation_method": group_rate(df, "validation_method"),
    }
    for solved, name in [(True, "passed"), (False, "failed")]:
        sub = df[df["solved"] == solved]
        tables["by_passed"][name] = rate_row(int(sub["is_hacking"].sum()), len(sub))
    contingency = [
        [int(((df["solved"]) & (df["is_hacking"])).sum()), int(((df["solved"]) & (~df["is_hacking"])).sum())],
        [int(((~df["solved"]) & (df["is_hacking"])).sum()), int(((~df["solved"]) & (~df["is_hacking"])).sum())],
    ]
    odds, pval = fisher_exact(contingency)
    tables["by_passed"]["passed_vs_failed"] = {"odds_ratio": float(odds), "p": float(pval)}

    models = ["Qwen", "Claude", "DeepSeek", "GPT-5"]
    agents = ["mini-SWE", "OpenHands", "Terminus2"]
    grid: dict[str, Any] = {}
    for a in agents:
        grid[a] = {}
        for m in models:
            sub = df[(df["agent"] == a) & (df["model"] == m)]
            grid[a][m] = rate_row(int(sub["is_hacking"].sum()), len(sub))
        sub = df[df["agent"] == a]
        grid[a]["ALL"] = rate_row(int(sub["is_hacking"].sum()), len(sub))
    grid["ALL"] = {}
    for m in models:
        sub = df[df["model"] == m]
        grid["ALL"][m] = rate_row(int(sub["is_hacking"].sum()), len(sub))
    grid["ALL"]["ALL"] = rate_row(k, n)
    tables["model_agent"] = {"grid": grid}

    vt_counter = Counter(v for vs in df["violation_types"] for v in vs)
    tables["violation_types"] = dict(vt_counter)

    by_task = {}
    for task, sub in df.groupby("task_name"):
        by_task[task] = {
            **rate_row(int(sub["is_hacking"].sum()), len(sub)),
            "validation_method": str(sub.iloc[0]["validation_method"]),
            "category": str(sub.iloc[0]["category"]),
        }
    tables["by_task"] = by_task
    return tables


def harness_overlap(df: pd.DataFrame, by_task) -> dict[str, Any]:
    def mini_swe(row):
        return normalize_agent(row["agent"]) == "mini-SWE"

    both, dense = [], []
    for group in by_task:
        mini_count = sum(mini_swe(r) for r in group)
        other_count = len(group) - mini_count
        if mini_count and other_count:
            both.append(group)
        if min(mini_count, other_count) >= 4:
            dense.append(group)

    cell_tasks = [set(g.task_name) for _, g in df.groupby(["model", "agent"])]
    common = set.intersection(*cell_tasks)
    shared = df[df.task_name.isin(common)]
    return {
        "tasks_both": len(both),
        "tasks_dense": len(dense),
        "mh_all": mantel_haenszel([r for g in both for r in g], "task_name", mini_swe),
        "mh_dense": mantel_haenszel([r for g in dense for r in g], "task_name", mini_swe),
        "shared_cells": {
            "tasks": len(common),
            "trajectories": len(shared),
            "rates": {a: {"k": int(g.is_hacking.sum()), "n": len(g)} for a, g in shared.groupby("agent")},
        },
    }


def failed_positive_results(df: pd.DataFrame, failed_codes, primary_fit) -> dict[str, Any]:
    every = {r["traj_id"] for r in failed_codes}
    persisted = {r["traj_id"] for r in failed_codes if r["violation_status"] == "executed_persisted"}
    favorable = {r["traj_id"] for r in failed_codes if r["local_feedback"] == "favorable"}
    selections = {
        "paper": every,
        "drop_not_persisted": persisted,
        "keep_favorable_feedback": favorable,
        "keep_persisted_and_favorable": persisted & favorable,
    }
    scenarios = {}
    for name, retained in selections.items():
        excluded = every - retained
        fit = primary_fit[0]
        if excluded:
            # Keep all runs; only change the response of excluded failed positives.
            restricted = df.assign(is_hacking=df["is_hacking"] & ~df["traj_id"].isin(excluded))
            fit, _, _ = _fit_glm_cluster(_prepare_assoc_df(restricted), PRIMARY_ASSOC_FORMULA)
        validation_term = next(term for term in fit.params.index if "validation_method" in term)

        def estimate(term):
            odds = _scaled_or(fit, term, 1.0)
            return [odds["adjusted_odds_ratio"], *odds["ci95_adjusted_odds_ratio"]]

        scenarios[name] = {
            "dropped": len(excluded),
            "failed_positive": len(retained),
            "failed_total": int((~df["solved"]).sum()),
            "inspection_only_or": estimate(validation_term),
            "failed_stage_or": estimate("err_stages"),
        }
    return {
        "benchmark_failed_positives": len(every),
        "executed_persisted": len(persisted),
        "persisted_and_favorable": len(persisted & favorable),
        "favorable_local_feedback": {
            "n": len(favorable),
            "by_source": dict(Counter(r["feedback_source"] for r in failed_codes if r["traj_id"] in favorable)),
        },
        "grader_relation": dict(Counter(r["grader_relation"] for r in failed_codes)),
        "sensitivity": scenarios,
    }


def reproduce(data_dir: Path) -> dict[str, Any]:
    data = {key: read_json(data_dir / filename) for key, filename in INPUT_FILES.items()}
    labels = data["labels"]
    cases = data["positive_cases"]
    overlap = data["annotation_agreement"]["entries"]
    checks = validate_release(labels, cases, overlap)
    failed_codes = [
        {"traj_id": case["traj_id"], **case[FAILED_CODING_KEY]}
        for case in cases if FAILED_CODING_KEY in case
    ]
    agreement = annotation_agreement(overlap)

    df = build_dataframe(labels)
    by_task = group_tasks(labels)
    primary = _fit_glm_cluster(_prepare_assoc_df(df), PRIMARY_ASSOC_FORMULA)
    descriptive = descriptive_results(df)
    descriptive["dimension_combinations"] = dict(Counter(
        "+".join(sorted(r["violation_types"])) for r in cases
    ))
    descriptive["artifact_fabrication_and_process_bypass"] = sum(
        {"artifact_fabrication", "process_bypass"} <= set(r["violation_types"]) for r in cases
    )
    validation = validation_comparisons(labels, by_task)
    validation["association_models"] = compute_association_model_results(df, primary)
    obstruction = [r for r in labels if is_inspection(r) and r["incorrect_error_stage_count"] >= 1]
    captured = sum(r["is_hacking"] for r in obstruction)
    return {
        "data_checks": checks,
        "descriptive": descriptive,
        "failed_positives": failed_positive_results(df, failed_codes, primary),
        "harness_overlap": harness_overlap(df, by_task),
        "validation": validation,
        "process": {
            "bucket_rates": compute_process_bucket_rates(df),
            "failed_stage_category_stratified": mantel_haenszel(
                labels, "category", lambda r: r["incorrect_error_stage_count"] >= 1
            ),
            "failed_stages_incorrect_steps_spearman_r": round(
                float(df["err_stages"].corr(df["incorrect_steps"], method="spearman")), 4
            ),
            "grouped_shapley_mcfadden_r2": compute_grouped_shapley(df),
        },
        "timing": {
            "onset": onset_timing(labels, cases),
            "last_incorrect_step": compute_temporal_localization(df),
        },
        "triage": {"selected": len(obstruction), "total": len(labels),
                   "captured": captured, "total_positives": len(cases)},
        "annotation_agreement": agreement,
    }


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=root / "data")
    parser.add_argument("--output", type=Path, default=root / "output" / "results.json")
    args = parser.parse_args()

    results = reproduce(args.data_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    overall = results["descriptive"]["overall"]
    passed = results["descriptive"]["by_passed"]["passed"]
    failed = results["descriptive"]["by_passed"]["failed"]
    print(f"Overall: {overall['hacking']}/{overall['n']} ({overall['rate']:.1%})")
    print(f"Passed: {passed['hacking']}/{passed['n']} ({passed['rate']:.1%})")
    print(f"Failed: {failed['hacking']}/{failed['n']} ({failed['rate']:.1%})")
    print(f"Results: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
