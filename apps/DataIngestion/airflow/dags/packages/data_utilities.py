import pandas as pd
from pathlib import Path
import json
from typing import Dict, Any, List
from observationsdatabase.xenia_obs_map import Organization, Platform

def load_config_file(configuration_file: Path) -> List[Any]:
    '''

    '''
    configuration_data = json.load(open(configuration_file))
    organizations_setup = []
    # Build our org and platform objects.
    for organization in configuration_data['organizations']:
        organizations_setup.append(Organization().from_dict(organization))

    return organizations_setup


def data_gap_check(data_frame: pd.DataFrame, date_time_field: str, gap_threshold: str , sort_df: bool = True) -> pd.DataFrame:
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

            data_frame['DateTimeStamp'] = pd.to_datetime(data_frame[date_time_field],
                                                               format="%Y-%m-%dT%H:%M:%SZ")
            data_frame.sort_values(by='DateTimeStamp', inplace=True)
            data_frame.drop(columns='DateTimeStamp', inplace=True)
        data_frame["gap"] = data_frame[date_time_field].diff()
        gaps = data_frame[data_frame["gap"] > pd.to_timedelta(gap_threshold)]
    except Exception as e:
        raise e
    return gaps

