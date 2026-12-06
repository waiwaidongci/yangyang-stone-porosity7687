"""Stack a linear physical baseline with a nonlinear saturation estimator."""
import numpy as np
from sklearn.ensemble import StackingRegressor
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import KFold, train_test_split
from sklearn.neighbors import KNeighborsRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


FIELDS = ("dry_density", "echo_speed", "capillary_rate", "fissure_mm")
REPEAT_DISAGREEMENT = 2.7
PRIORITY_POROSITY = 28.0

# The same fixed batch holdout is used for every candidate neighbor library so
# that swapping the stacking model's reference photos is the only change.
HOLDOUT_TEST_SIZE = 0.25
HOLDOUT_RANDOM_STATE = 51
STACK_CV_SPLITS = 5
STACK_CV_RANDOM_STATE = 36
LINEAR_RIDGE_ALPHA = 1.4
META_RIDGE_ALPHA_DEFAULT = 2.0
NEIGHBOR_COUNT = 5
MIN_REFERENCE_ROWS = 5


def holdout_indices(row_count):
    """Return the deterministic ``(train, test)`` index split for a batch."""
    return train_test_split(
        np.arange(row_count), test_size=HOLDOUT_TEST_SIZE, random_state=HOLDOUT_RANDOM_STATE
    )


def _build_stacking(meta_alpha):
    linear = make_pipeline(StandardScaler(), Ridge(alpha=LINEAR_RIDGE_ALPHA))
    local = make_pipeline(
        StandardScaler(), KNeighborsRegressor(n_neighbors=NEIGHBOR_COUNT, weights="distance")
    )
    return StackingRegressor(
        estimators=[("linear", linear), ("local", local)],
        final_estimator=Ridge(alpha=meta_alpha),
        cv=KFold(n_splits=STACK_CV_SPLITS, shuffle=True, random_state=STACK_CV_RANDOM_STATE),
        n_jobs=1,
    )


def fit_stack(rows, params):
    """Fit the unchanged stacking model on the batch's own reference split."""
    readings = matrix(rows, FIELDS)
    pore_space = matrix(rows, ["porosity_pct"]).ravel()
    if np.ptp(pore_space) < 1:
        raise ValueError("Reference porosity must span at least one percentage point.")
    train, test = holdout_indices(len(rows))
    meta_alpha = getattr(params, "meta_alpha", None)
    if meta_alpha is None:
        meta_alpha = params["meta_alpha"] if isinstance(params, dict) else META_RIDGE_ALPHA_DEFAULT
    model = _build_stacking(meta_alpha)
    model.fit(readings[train], pore_space[train])
    return {
        "model": model,
        "readings": readings,
        "pore_space": pore_space,
        "train": train,
        "test": test,
    }


def _record(rows, index, estimate, linear_estimate, local_estimate, disagreement):
    return {
        "id": rows[index]["id"],
        "estimated_porosity_pct": number(estimate),
        "linear_porosity_pct": number(linear_estimate),
        "local_porosity_pct": number(local_estimate),
        "measured_porosity_pct": number(rows[index]["porosity_pct"]),
        "base_disagreement_pct": number(disagreement),
        "bench_lane": "repeat_capillary" if disagreement >= REPEAT_DISAGREEMENT else (
            "priority_saturation" if estimate >= PRIORITY_POROSITY else "routine_saturation"
        ),
        "review": bool(disagreement >= REPEAT_DISAGREEMENT or estimate >= PRIORITY_POROSITY),
    }


def _report(fit, combined, linear_holdout, local_holdout, reference_info=None):
    rows = fit["rows"]
    test = fit["test"]
    pore_space = fit["pore_space"]
    disagreement = np.abs(linear_holdout - local_holdout)
    model = fit["model"]
    records = [
        _record(rows, index, estimate, a, b, diff)
        for index, estimate, a, b, diff in zip(
            test, combined, linear_holdout, local_holdout, disagreement
        )
    ]
    diagnostics = {
        "base_meta_weights": dict(zip(("linear", "local"), map(number, model.final_estimator_.coef_))),
        "meta_intercept": number(model.final_estimator_.intercept_),
        "out_of_fold_splits": STACK_CV_SPLITS,
        "repeat_above_difference_pct": REPEAT_DISAGREEMENT,
        "priority_at_porosity_pct": PRIORITY_POROSITY,
    }
    if reference_info is not None:
        diagnostics["reference_library"] = reference_info
    return {
        "metrics": {
            "holdout_mae": number(mean_absolute_error(pore_space[test], combined)),
            "linear_only_mae": number(mean_absolute_error(pore_space[test], linear_holdout)),
            "neighbors_only_mae": number(mean_absolute_error(pore_space[test], local_holdout)),
            "repeat_measurements": int(np.count_nonzero(disagreement >= REPEAT_DISAGREEMENT)),
        },
        "diagnostics": diagnostics,
        "records": records,
    }


def evaluate(rows, params, fit=None):
    fit = fit or fit_stack(rows, params)
    fit["rows"] = rows
    model = fit["model"]
    readings = fit["readings"]
    test = fit["test"]
    linear_holdout, local_holdout = model.transform(readings[test]).T
    combined = np.clip(model.predict(readings[test]), 0, 100)
    return _report(fit, combined, linear_holdout, local_holdout)


def evaluate_reference_library(rows, params, reference_rows, library_id=None, fit=None):
    """Score a candidate neighbor library by swapping only the local route's refs.

    The fixed holdout split, the fitted linear route and the stacked meta
    coefficients stay exactly as in :func:`evaluate`. The K-nearest-neighbour
    base route is refitted on ``reference_rows`` (the candidate's reference
    slices) with the same hyper-parameters, and the unchanged meta ridge combines
    the two base predictions.
    """
    if not reference_rows:
        raise ValueError("A neighbor library must contain at least one reference slice.")
    if len(reference_rows) < MIN_REFERENCE_ROWS:
        raise ValueError(f"A neighbor library needs at least {MIN_REFERENCE_ROWS} reference slices.")
    fit = fit or fit_stack(rows, params)
    fit["rows"] = rows
    model = fit["model"]
    readings = fit["readings"]
    pore_space = fit["pore_space"]
    test = fit["test"]

    reference_readings = matrix(reference_rows, FIELDS)
    reference_target = matrix(reference_rows, ["porosity_pct"]).ravel()
    neighbor_count = min(NEIGHBOR_COUNT, len(reference_rows))
    candidate_local = make_pipeline(
        StandardScaler(), KNeighborsRegressor(n_neighbors=neighbor_count, weights="distance")
    )
    candidate_local.fit(reference_readings, reference_target)

    linear_holdout = model.named_estimators_["linear"].predict(readings[test])
    local_holdout = candidate_local.predict(readings[test])
    final_estimator = model.final_estimator_
    combined = np.clip(
        final_estimator.intercept_
        + final_estimator.coef_[0] * linear_holdout
        + final_estimator.coef_[1] * local_holdout,
        0,
        100,
    )
    reference_ids = [slice_row["id"] for slice_row in reference_rows]
    reference_info = {
        "library_id": str(library_id) if library_id is not None else None,
        "reference_count": len(reference_rows),
        "reference_ids": reference_ids,
        "neighbor_count": neighbor_count,
        "swapped_route": "local_neighbors",
    }
    report = _report(fit, combined, linear_holdout, local_holdout, reference_info=reference_info)
    return report
