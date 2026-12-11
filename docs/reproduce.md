# Reproduce the audit results

Install the dependencies in Python 3.10+ and run [reproduce_results.py](../code/reproduce_results.py) from the repository root:

```bash
python -m pip install -r requirements.txt
python code/reproduce_results.py
```

After installation, the script reads the three release JSON files offline. It needs no raw logs and renders no figures. It writes one file, `output/results.json`; pass `--output` to write elsewhere. The summary should report 109/597 positives overall, 4/163 among passed runs, and 105/434 among failed runs.

## Reading the report

- `data_checks`, `descriptive`, and `harness_overlap`: checks of the three files, prevalence and Wilson intervals, dimension counts, and shared-task harness comparisons.
- `failed_positives`: persistence, local feedback, grader attribution, and sensitivity models. Each sensitivity scenario relabels excluded failed positives without dropping runs.
- `validation` and `process`: validation contrasts, adjusted models, process-bucket rates with task-clustered intervals, Spearman correlation between failed stages and incorrect steps, and grouped Shapley contributions.
- `timing`: located onsets (`onset_round / max_round` over 108 cases), comparisons against the **first** failed step (80 comparable cases out of 82 positives with a failed stage), and the separate distribution of the **last** incorrect step (`last_incorrect_step / step_count` over runs with `last_incorrect_step > 0`).
- `triage` and `annotation_agreement`: retrospective triage counts and [agreement point estimates](annotation_agreement.md). The release does not recompute the agreement confidence intervals.

To check a case against a raw log, see the [dataset card](dataset_card.md#evidence-and-disclosure). The optional [archive fetcher](../code/fetch_codetracebench.py) uses the pinned upstream revision and requires a separate `pip install huggingface_hub`.
