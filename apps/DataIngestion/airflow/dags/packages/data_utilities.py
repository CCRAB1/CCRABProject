import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
from observationsdatabase.xenia_obs_map import Organization


def load_config_file(configuration_file: Path) -> List[Any]:
    """ """
    configuration_data = json.load(open(configuration_file))
    organizations_setup = []
    # Build our org and platform objects.
    for organization in configuration_data["organizations"]:
        organizations_setup.append(Organization().from_dict(organization))

    return organizations_setup


def data_gap_check(
    data_frame: pd.DataFrame,
    date_time_field: str,
    gap_threshold: str,
    sort_df: bool = True,
) -> pd.DataFrame:
    """
    Identifies rows in a time-ordered DataFrame where the elapsed time since the
    previous row exceeds a specified threshold.

    The function can normalize and sort the timestamp column before calculating
    time differences. When sorting is enabled, the timestamp field is converted to
    UTC-aware datetime values, sorted in ascending order, and then used to compute
    the gap between consecutive records. The returned DataFrame contains only rows
    whose computed gap is greater than the provided threshold.

    This function modifies the provided DataFrame in place by converting the
    timestamp column when sorting is enabled, reordering rows when sorting is
    enabled, and adding a gap column containing the difference from the previous
    timestamp.

    Parameters:
        data_frame: DataFrame containing the timestamp data to inspect.
        date_time_field: Name of the column containing date and time values.
        gap_threshold: Time duration threshold used to determine whether a gap is
            significant. The value must be interpretable by pandas as a timedelta.
        sort_df: Whether to convert and sort the DataFrame by the timestamp column
            before checking for gaps.

    Returns:
        DataFrame containing rows where the computed gap is greater than the
        specified threshold.

    Raises:
        KeyError: If the specified timestamp column is not present in the
            DataFrame.
        ValueError: If the threshold cannot be converted to a pandas timedelta.
        TypeError: If timestamp values or the threshold are incompatible with the
            required pandas datetime or timedelta operations.
    """
    # The files aren't sorted by date/time from the API. We'll do that here.
    try:
        if sort_df:
            data_frame[date_time_field] = pd.to_datetime(
                data_frame[date_time_field],
                utc=True,
                errors="coerce",
            )

            data_frame["DateTimeStamp"] = pd.to_datetime(
                data_frame[date_time_field], format="%Y-%m-%dT%H:%M:%SZ"
            )
            data_frame.sort_values(by="DateTimeStamp", inplace=True)
            data_frame.drop(columns="DateTimeStamp", inplace=True)
        data_frame["gap"] = data_frame[date_time_field].diff()
        gaps = data_frame[data_frame["gap"] > pd.to_timedelta(gap_threshold)]
    except Exception as e:
        raise e
    return gaps


def notify_processing(stage: str, messages: list[str], success: bool = False) -> None:
    """Email a stage summary to the current DAG's recipients when messages exist.

    Set success to True for a success summary. Delivery errors are logged without
    failing the calling task.
    """
    if not messages:
        return

    outcome = "success" if success else "failure"
    try:
        from airflow.providers.smtp.notifications.smtp import send_smtp_notification
        from airflow.sdk import get_current_context

        context = get_current_context()
        dag = context["dag"]
        details = "\n".join(messages)
        summary = "completed successfully" if success else "encountered errors"
        message = (
            f"{dag.dag_id} {summary} during {stage}.\n"
            f"Run: {context['run_id']}\n\n{details}\n\n"
        )
        if not success:
            message += "See the Airflow task log for the full errors."
        subject_outcome = "success" if success else "errors"
        notifier = send_smtp_notification(
            from_email="terrashoredata@gmail.com",
            to=dag.default_args["email"],
            subject="{{ dag.dag_id }} processing "
            + subject_outcome
            + " during {{ processing_stage }}",
            html_content="<pre>{{ processing_message | e }}</pre>",
        )
        notifier({**context, "processing_stage": stage, "processing_message": message})
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not send the %s %s email", stage, outcome
        )


def notify_processing_failures(stage: str, failures: list[str]) -> None:
    """Email one summary for a stage with failures."""
    notify_processing(stage, failures, success=False)


def notify_processing_success(stage: str, successes: list[str]) -> None:
    """Email one summary for a stage with successful processing results."""
    notify_processing(stage, successes, success=True)


def qaqc_files(
    file_list: List[str | Path],
    output_directory: str | Path,
    checks: Dict[str, Dict[str, Dict[str, Any]]],
    date_time_field: str | None = None,
) -> List[str]:
    """Run ioos_qc QARTOD checks on CSVs and return output paths for the next task.

    ``checks`` maps measurement columns to test names and ioos_qc keyword options::

        {"temperature": {
            "gross_range_test": {"fail_span": [-5, 50], "suspect_span": [0, 35]},
            "flat_line_test": {
                "suspect_threshold": 600, "fail_threshold": 1200, "tolerance": 0.01
            },
            "spike_test": {"suspect_threshold": 5, "fail_threshold": 10}
        }}

    Flat-line thresholds are seconds; tolerance is in measurement units and must
    be positive (ioos_qc uses a strict less-than comparison). Supply a timestamp
    column containing datetime strings when using that test. Timestamps must be
    valid and unique within each file. Each file must represent one time series;
    flat-line history does not cross file boundaries. ioos_qc estimates the sample
    interval from the median timestamp difference, so use regularly sampled data.
    Spike checks also require timestamps and run in chronological order, comparing
    each value with its neighbors within the file. Spike thresholds are in
    measurement units; the default method is "average". Endpoints are unknown (2).

    Outputs are named ``<source name>-qaqc.csv`` and retain input rows and columns,
    with added ``F_<column>_<test>`` QARTOD flags (1 good, 2 unknown, 3 suspect,
    4 fail, 9 missing). Missing measurements are flagged 9 even for short series.
    Source files are never overwritten. Errors propagate to fail the calling task.
    """
    from ioos_qc import qartod

    supported_tests = {
        "gross_range_test": qartod.gross_range_test,
        "flat_line_test": qartod.flat_line_test,
        "spike_test": qartod.spike_test,
    }
    if not checks:
        raise ValueError("At least one QAQC check is required")
    needs_time = False
    for column, tests in checks.items():
        if not tests:
            raise ValueError(f"No QAQC tests configured for {column}")
        for test_name, options in tests.items():
            if test_name not in supported_tests:
                raise ValueError(f"Unsupported QAQC test: {test_name}")
            if test_name == "spike_test":
                needs_time = True
                suspect = options.get("suspect_threshold")
                fail = options.get("fail_threshold")
                if suspect is None and fail is None:
                    raise ValueError("At least one spike threshold is required")
                for threshold in (suspect, fail):
                    if threshold is not None and threshold <= 0:
                        raise ValueError("Spike thresholds must be positive")
                if suspect is not None and fail is not None and suspect > fail:
                    raise ValueError(
                        "Spike suspect threshold must not exceed fail threshold"
                    )
            if test_name == "flat_line_test":
                needs_time = True
                if options.get("tolerance", 0) <= 0:
                    raise ValueError("Flat-line tolerance must be positive")
                suspect = options["suspect_threshold"]
                fail = options["fail_threshold"]
                if not 0 < suspect <= fail:
                    raise ValueError(
                        "Flat-line thresholds must satisfy 0 < suspect <= fail"
                    )
    if needs_time and not date_time_field:
        raise ValueError("date_time_field is required for flat-line and spike checks")

    output_directory = Path(output_directory)
    # Detect collisions before writing any files, including source/output overlap.
    sources = []
    destinations = []
    for filename in file_list:
        source = Path(filename).resolve()
        destination = (output_directory / f"{source.name}-qaqc.csv").resolve()
        if destination in destinations:
            raise ValueError(f"Duplicate QAQC output path: {destination}")
        sources.append(source)
        destinations.append(destination)
    for destination in destinations:
        if destination in sources:
            raise ValueError(f"QAQC output would overwrite an input: {destination}")

    output_directory.mkdir(parents=True, exist_ok=True)
    output_files = []
    for source, destination in zip(sources, destinations):
        frame = pd.read_csv(source)
        ordered = frame
        times = None
        if needs_time:
            times = pd.to_datetime(frame[date_time_field], utc=True, errors="raise")
            if times.isna().any() or times.duplicated().any():
                raise ValueError(f"Missing or duplicate timestamps in {source}")
            order = times.sort_values(kind="stable").index
            ordered = frame.loc[order]
            times = times.loc[order].dt.tz_localize(None).to_numpy()
        for column, tests in checks.items():
            values = pd.to_numeric(ordered[column], errors="raise").to_numpy(
                dtype=float
            )
            for test_name, options in tests.items():
                flag_column = f"F_{column}_{test_name}"
                if flag_column in frame.columns:
                    raise ValueError(
                        f"Flag column already exists in {source}: {flag_column}"
                    )
                if ordered.empty:
                    flags = pd.Series(index=ordered.index, dtype="uint8")
                else:
                    if test_name == "flat_line_test":
                        result = qartod.flat_line_test(values, times, **options)
                    else:
                        result = supported_tests[test_name](values, **options)
                    flags = pd.Series(result, index=ordered.index, dtype="uint8")
                    flags.loc[pd.isna(values)] = 9
                frame[flag_column] = flags.reindex(frame.index)
        frame.to_csv(destination, index=False)
        output_files.append(str(destination))
    return output_files
