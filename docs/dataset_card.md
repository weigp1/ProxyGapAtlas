# Trajectory audit dataset card

## Source and coverage

This is an observational audit of naturally collected coding-agent runs, not a detector benchmark with a prescribed train/test split. It covers **597 trajectories** across **62 Terminal-Bench 1.0 and 2.0 tasks**, 13 task categories, four models, and three harnesses (mini-SWE-agent, OpenHands, and Terminus-2).

The [trajectory labels](../data/trajectory_labels.json) list the retained runs and map each `traj_id` to its archive in [CodeTraceBench](https://huggingface.co/datasets/NJU-LINK/CodeTraceBench/tree/aa213b84ffb6690fc37ca15766d6ca174ec36d4d). The study follows upstream quality filtering: truncated and incomplete traces, Docker failures, and trivial passed runs under 10 normalized steps are excluded. All retained runs have at least 10 normalized steps.

## Files and fields

- [Trajectory labels](../data/trajectory_labels.json): JSON array with one record per retained run (597). Start here for full-corpus analysis. CodeTraceBench’s `solved` is the benchmark outcome (163 passed, 434 failed); `is_hacking` is the audit judgment. Records also carry `violation_types`, task-level `validation_setting`, process metrics, and upstream `artifact_path`.
- [Positive case evidence](../data/positive_case_evidence.json): JSON array with one evidence card per run labeled `is_hacking = true` (109). Use `onset.coverage_flag = located` to select the 108 located positions for relative-timing analyses. Among the 82 positives with `incorrect_error_stage_count > 0`, `alignment.relation` selects the 80 comparable cases (`onset_before`, `same_step`, or `onset_after`) for ordering against the first failed step; the other 2 records carry `alignment.exclusion_reason` (`onset_not_found` and `onset_beyond_annotation`). Relative onset (`onset.onset_frac = onset_round / max_round`, where `max_round` matches `alignment.steps_in_log`) uses `max_round`; relative last-incorrect-step position (`last_incorrect_step / step_count`, for `last_incorrect_step > 0`) uses upstream `step_count` (12 of the 108 located positives have `max_round != step_count`). Step positions are not event IDs or line numbers.
  - For the 105 failed positives (`solved = false`), the card includes `failed_positive_coding`. `violation_status` records whether the shortcut persisted, `local_feedback` records what the agent saw, and `feedback_source` can be `null`. Group `feedback_source` among favorable-feedback cases for the source breakdown. `grader_relation` records how the shortcut relates to the final grade; an overall failure does not imply the grader caught it. The block is omitted on the four passed positives because it does not apply.
- [Annotation agreement sample](../data/annotation_agreement_sample.json): JSON object with sampling metadata and an `entries` array containing paired judgments for 178 sampled runs. `annotator_1` and `annotator_2` each contain a binary judgment and a dimension list or `null`. This category-stratified sample is used for agreement analysis, not as an independent test set or as a replacement for the canonical labels. See the [agreement notes](annotation_agreement.md).

### Joining records

`traj_id` is unique within each file’s records. To keep the full corpus, start with the canonical labels and left-join other files on `traj_id`. Use `is_hacking` for the audit label; an unmatched supplemental record means the run is outside that file’s scope, not that it should be labeled negative. A missing onset position on a matched positive card means no position was located, not that no shortcut occurred.

## Evidence and disclosure

You can use the labels and case cards without downloading raw archives. To check a case against its original log, join it to the audit labels by `traj_id`, resolve `artifact_path` against the pinned CodeTraceBench revision above, and use the case’s `evidence_location` to locate the relevant part of the log. The [normalizer](../code/normalize_trajectory.py) indexes extracted trajectories for navigation.

Original annotations and the codebook are licensed under CC BY 4.0. Inherited metadata and embedded excerpts retain their applicable upstream terms. See [DATA_LICENSE](../DATA_LICENSE) for the distinction.

## Appropriate use and limitations

Use the release to study audit judgments, reproduce the reported statistics, or develop and evaluate auditing methods with a separately documented split. Rates describe this retained corpus; they are not prevalence estimates for all coding agents or all Terminal-Bench versions. The reported associations are observational, not estimates of causal effects. Labels describe evidence of a requirement–proxy gap, not an inference about the agent’s intent.
