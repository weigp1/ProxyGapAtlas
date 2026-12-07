# Overlap annotation agreement

[The overlap sample](../data/annotation_agreement_sample.json) covers 178 trajectories in a 30% sample stratified by task category (seed 42). Use it to reproduce the agreement estimates; use the [trajectory labels](../data/trajectory_labels.json) for prevalence and other corpus analyses.

## What these numbers measure

The two judgments in each entry are the values used to calculate the agreement figures reported in the paper. They are separate from the final labels used for corpus-wide analysis.

- **Binary:** 171/178 matches (96.1%), Cohen’s κ = 0.8539, PABAK = 0.9213 (`annotator_1`: 30 positives; `annotator_2`: 27 positives).
- **Exact dimension set:** 166/178 matches (93.3%), Cohen’s κ = 0.7621, PABAK = 0.8652. Each distinct set is one nominal category, including the empty set.

Run [reproduce_results.py](../code/reproduce_results.py) and read `annotation_agreement` in `output/results.json`. The report reproduces these point estimates and contingency counts, not the confidence intervals reported in the paper.

## Reading the comparison

- `annotator_1` and `annotator_2` each store `is_hacking` and `violation_types`. Compare the two judgments directly.
- `violation_types` is compared as a set. A recorded `null` is preserved in the data and counted as an empty set only for the agreement calculation.

- Binary and dimension-set agreement are computed separately. One entry records `is_hacking: true` with `violation_types: []` in `annotator_2`; [reproduce_results.py](../code/reproduce_results.py) evaluates the recorded values directly.
