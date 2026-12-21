import csv
import json
import logging
import os
import time
from datetime import datetime, timedelta
from math import ceil
from math import floor as math_floor
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

import numpy as np
import pandas as pd
import pendulum
import pytz
from airflow.sdk import Variable, dag, task
from datautilities.ccrab_api.client import CCRABAuthenticationError, CCRABRestClient
from datautilities.epa.epa_calculations import apply_epa_correction, calculate_aqi
from datautilities.purple_air_api.PurpleAPIWrapper import (
    PurpleAirClient,
)
from django.db import transaction
from ioos_qc.config import QcConfig
from ioos_qc.results import collect_results
from ioos_qc.streams import PandasStream
from observationsdatabase.xenia_obs_map import Organization, Platform
from packages.archiving import add_to_archive_zip, zip_directory_relative
from packages.data_utilities import data_gap_check, load_config_file
from packages.django_setup import close_django_connections, setup_django

logger = logging.getLogger(__name__)
logger.setLevel(logging.NOTSET)

# remote_debug = os.getenv("AIRFLOW_REMOTE_DEBUG", "False")
# remote_debug = bool(Variable.get("DEBUG_PURPLE_AIR", 0))
remote_debug = "False"
if remote_debug == "True":
    import pydevd_pycharm

    logger.info("Attaching debugger")
    pydevd_pycharm.settrace(
        os.getenv("PYDEVD_HOST", "host.docker.internal"),
        port=int(os.getenv("PYDEVD_PORT", "5678")),
        stdout_to_server=True,
        stderr_to_server=True,
        suspend=os.getenv("PYDEVD_SUSPEND", "False").lower() in {"1", "true", "yes"},
    )

default_args = {
    "owner": "airflow",
    "email": ["ChiefDan@gmail.com"],
    "email_on_failure": True,
    "email_on_retry": False,
    "start_date": pendulum.datetime(2026, 1, 1, tz="UTC"),
}


@dag(
    dag_id="purple_air_processing",
    schedule="*/30 1-23 * * *",
    max_active_runs=1,
    catchup=False,
    tags=["purpleair", "ccrab"],
    default_args=default_args,
)
def purple_air_processing():

    @task()
    def get_configuration() -> str:
        try:
            # maybe_attach_debugger()

            logger.info("Retrieving configuration")
            base_directory = (
                Path(Variable.get("BASE_PROCESSING_DIRECTORY"))
                / "purple_air"
                / "config"
            )
            logger.info(f"Base directory: {base_directory}")
            # Make sure out destination directory exists.
            base_directory.mkdir(parents=True, exist_ok=True)
            config_file_path = base_directory / "purple_air_config.json"
            ccrab_base_url = Variable.get("CCRAB_API_URL", None)
            ccrab_api = CCRABRestClient(
                base_url=ccrab_base_url, verify=get_requests_verify(ccrab_base_url)
            )
            ccrab_user = Variable.get("CCRAB_API_USERNAME", None)
            ccrab_pwd = Variable.get("CCRAB_API_USER_PASSWORD", None)
            # Get the access token to use for the API calls.
            try:
                ccrab_token = ccrab_api.obtain_token(
                    username=ccrab_user, password=ccrab_pwd
                )
            except CCRABAuthenticationError:
                logger.error(
                    "Unable to authenticate with CCRAB API. Attempting to create a new token."
                )
                ccrab_api.register_user(username=ccrab_user, password=ccrab_pwd)
            organizations_setup = ccrab_api.platform_configuration(
                data_source="purple_air"
            )
            json.dump(organizations_setup, open(config_file_path, "w"))
        except Exception as e:
            logger.exception(e)
            raise e
        return str(config_file_path)

    @task()
    def decide_mode() -> Dict:
        """
        #### decide_mode task

        Decide whether to run 'rest' or 'local' mode.
        mode can be provided as DAG conf, Airflow Variable, or left None to run 'auto' detection.
        Returns a small config dict with resolved_mode and useful paths.

        **Inputs:** None
        **Outputs:** dict
        """
        # precedence: dagrun.conf -> supplied arg -> Variable -> auto
        # dag_conf_mode =

        base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
        local_path = (
            base_dir
            / Path(Variable.get("PURPLE_AIR_WORKING_DIRECTORY"))
            / Path(Variable.get("RAW_DATA_DIRECTORY"))
        )
        # If user passes a conf via dag run, Airflow will pass it; we handle via Variable for now.
        requested = Variable.get("PURPLE_AIR_CSV_PIPELINE_MODE", "auto").lower()
        assert requested in ("auto", "local", "rest"), (
            "mode must be 'auto', 'local', or 'rest'"
        )

        local_path.mkdir(parents=True, exist_ok=True)

        # auto-detect: if CSV files exist, use local. Otherwise use rest.
        if requested == "auto":
            found = list(local_path.glob("*.csv"))
            resolved_mode = "local" if len(found) > 0 else "rest"
        else:
            resolved_mode = requested

        logger.info(f"mode: {resolved_mode} directory_to_process: {str(local_path)}")

        return {"mode": resolved_mode, "directory_to_process": str(local_path)}

    def add_platform_file(platform_files, platform_handle, path, start, end):
        # The API request and raw filename record UTC wall times to whole seconds.
        platform_files.setdefault(platform_handle, []).append(
            {
                "path": str(path),
                "start_timestamp": start.replace(microsecond=0).timestamp(),
                "end_timestamp": end.replace(microsecond=0).timestamp(),
            }
        )

    def list_local_files(
        local_directory: str, config_file_name: Path
    ) -> Dict[str, Any]:
        """
        #### list_local_files helper

        Search the local_directory for all CSV files in the local directory.
        Input is the local directory, the output is a list of CSV files in that directory.

        **Inputs:** local_directory
        **Outputs:** run manifest
        """
        data_directory = Path(local_directory)
        local_csv_list = sorted(data_directory.glob("*.csv"))
        if not local_csv_list:
            raise FileNotFoundError(f"No CSV files found in {data_directory}")

        # Use the configured handle when its name includes a literal underscore or hyphen.
        handles_by_prefix = {}
        for organization in load_config_file(config_file_name):
            for handle in organization.list_platform_handles():
                platform = organization.get_platform(handle)
                sensor_index = platform.properties.get("external_identifier")
                handles_by_prefix[f"{handle.replace('.', '_')}-{sensor_index}"] = handle

        platform_files = {}
        start_dates = []
        end_dates = []
        for file_path in local_csv_list:
            try:
                prefix, start_text, end_text = file_path.stem.rsplit("-", 2)
                start = pytz.utc.localize(
                    datetime.strptime(start_text, "%Y%m%dT%H%M%S")
                )
                end = pytz.utc.localize(datetime.strptime(end_text, "%Y%m%dT%H%M%S"))
            except ValueError as exc:
                raise ValueError(
                    f"Unable to determine the processing interval from local file name: {file_path.name}"
                ) from exc
            handle = handles_by_prefix.get(prefix)
            if handle is None:
                handle = prefix.rsplit("-", 1)[0].replace("_", ".")
            add_platform_file(platform_files, handle, file_path, start, end)
            start_dates.append(start)
            end_dates.append(end)

        return {
            "source": "local",
            "platform_files_information": platform_files,
            "saved_data_files": [str(file_path) for file_path in local_csv_list],
            "start_timestamp": min(start_dates).timestamp(),
            "end_timestamp": max(end_dates).timestamp(),
        }

    def fetch_data_task(config_file_name: Path) -> Dict[str, Any]:
        """
        #### fetch_data_task task
        Using the Purple AIr API, this task retrieves the data for the platforms setup in the JSON config.

        **Inputs:** config
        **Outputs:** list[]
        """
        saved_start_dates = []
        saved_data_files = []
        platform_files = {}
        try:
            start_time = time.perf_counter()
            logger.info(
                f"Starting fetch_data_task with config file: {config_file_name}"
            )

            setup_django()
            from platforms_app.models import Multi_obs

            configuration_data = json.load(open(config_file_name))
            org_list = []
            # Build our org and platform objects.
            for organization in configuration_data["organizations"]:
                org_list.append(Organization().from_dict(organization))

            base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            data_directory = (
                base_dir
                / Path(Variable.get("PURPLE_AIR_WORKING_DIRECTORY"))
                / Path(Variable.get("RAW_DATA_DIRECTORY"))
            )
            data_directory = Path(data_directory)
            data_directory.mkdir(parents=True, exist_ok=True)

            last_retrieved_record_date = Variable.get(
                "last_retrieved_record_date", "1900-01-01 00:00:00"
            )
            purple_air_base_url = Variable.get("PURPLE_AIR_API_BASE_URL", None)
            purple_air_api_key = Variable.get("PURPLE_AIR_API_KEY", None)
            purple_api = PurpleAirClient(
                api_key=purple_air_api_key, base_url=purple_air_base_url, timeout=30.0
            )

            platform_count = 0

            end_date = datetime.now(pytz.utc)
            default_start_date = end_date - timedelta(hours=1)

            for organization in org_list:
                platform_handles = organization.list_platform_handles()
                logger.info(
                    f"Processing organization: {organization.short_name} with platforms: {platform_handles}"
                )

                platform_count += len(platform_handles)
                est_tz = pytz.timezone("US/Eastern")
                for platform_handle in platform_handles:
                    start_date = default_start_date
                    logger.info(
                        f"Looking up last record date/time for platform: {platform_handle}"
                    )
                    platform = organization.get_platform(platform_handle)
                    external_indentifier = platform.properties["external_identifier"]
                    # Let's get the latest date in the database then build our start/end dates for query from there.
                    latest_m_date = (
                        Multi_obs.objects.filter(
                            platform_handle=platform_handle,
                            m_date__isnull=False,
                        )
                        .order_by("-m_date")
                        .values_list("m_date", flat=True)
                        .first()
                    )
                    if latest_m_date is not None:
                        # Add a minute so we don't get the same record twice.'
                        start_date = latest_m_date.astimezone(pytz.utc) + timedelta(
                            minutes=1
                        )
                        # If the delta between start and end is more than 30 days, cut it to 30 days.
                        if (end_date - start_date) > timedelta(days=30):
                            start_date = end_date - timedelta(days=30)
                            logger.warning(
                                f"Latest Date: {latest_m_date} great than 30 days. Cutting start date to {start_date} for platform {platform_handle}"
                            )

                    try:
                        # These are the sensors we want to retrieve from PUrple Air API.
                        fields = [
                            obs["source_obs"]
                            for obs in platform.observations
                            if obs["source_active"] == 1
                        ]

                        logger.info(
                            f"Getting sensor history for sensor_index {external_indentifier} Start: {start_date.astimezone(est_tz).strftime('%Y-%m-%d %H:%M:%S')}"
                            f" End: {end_date.astimezone(est_tz).strftime('%Y-%m-%d %H:%M:%S')} Fields: {fields}"
                        )
                        results = purple_api.get_sensor_history(
                            sensor_index=external_indentifier,
                            start_timestamp=start_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            end_timestamp=end_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            average=0,
                            fields=fields,
                            return_format="csv",
                            stream=True,
                        )
                        file_platform_handle = platform_handle.replace(".", "_")
                        output_file = data_directory / (
                            f"{file_platform_handle}-{external_indentifier}-"
                            f"{start_date.strftime('%Y%m%dT%H%M%S')}-"
                            f"{end_date.strftime('%Y%m%dT%H%M%S')}.csv"
                        )
                        logger.info(f"Writing to {output_file}")
                        try:
                            with open(output_file, "w") as out_file_obj:
                                for ndx, row in enumerate(results):
                                    out_file_obj.write(f"{row}\n")
                                logger.info(f"Wrote {ndx + 1} rows to {output_file}")
                            saved_data_files.append(str(output_file))
                            saved_start_dates.append(start_date)
                            add_platform_file(
                                platform_files,
                                platform_handle,
                                output_file,
                                start_date,
                                end_date,
                            )
                            # Let's check if we have a gap in the data/times. The data returned is not ordered
                            # so we load it up in a dataframe.
                            platform_file_df = pd.read_csv(output_file)
                            gaps = data_gap_check(
                                data_frame=platform_file_df,
                                date_time_field="time_stamp",
                                gap_threshold="3 minutes",
                                sort_df=True,
                            )
                            if not gaps.empty:
                                detected_at = datetime.now(pytz.utc).strftime(
                                    "%Y-%m-%d %H:%M:%S UTC"
                                )
                                logger.warning(
                                    "Found %d data gap(s) longer than 3 minutes for platform %s. File: %s",
                                    len(gaps),
                                    platform_handle,
                                    output_file,
                                )
                                for _, gap_row in gaps.iterrows():
                                    gap_end = gap_row["time_stamp"]
                                    gap_start = gap_end - gap_row["gap"]
                                    logger.warning(
                                        "Data gap for platform %s: %s to %s (UTC); elapsed time: %s. Detected at: %s",
                                        platform_handle,
                                        gap_start.strftime("%Y-%m-%d %H:%M:%S"),
                                        gap_end.strftime("%Y-%m-%d %H:%M:%S"),
                                        gap_row["gap"],
                                        detected_at,
                                    )
                            else:
                                logger.info(
                                    f"No gaps found for platform: {platform_handle} File: {output_file}"
                                )
                            """
                            # The files aren't sorted by date/time from the API. We'll do that here.
                            platform_file_df["time_stamp"] = pd.to_datetime(
                                platform_file_df["time_stamp"],
                                utc=True,
                                errors="coerce",
                            )

                            platform_file_df['DateTimeStamp'] = pd.to_datetime(platform_file_df['time_stamp'],
                                                                             format="%Y-%m-%dT%H:%M:%SZ")
                            platform_file_df.sort_values(by='DateTimeStamp', inplace=True)
                            platform_file_df.drop(columns='DateTimeStamp', inplace=True)
                            platform_file_df["gap"] = platform_file_df["time_stamp"].diff()
                            gaps = platform_file_df[platform_file_df["gap"] > pd.to_timedelta("3 minutes")]
                            if not gaps.empty:
                                logger.warning(f"Gap in data for platform: {platform_handle} File: {output_file} Gaps: {gaps}")
                            else:
                                logger.info(f"No gaps found for platform: {platform_handle} File: {output_file}")
                            """
                        except Exception as e:
                            logger.error(f"Failed to write file: {output_file}")

                            raise e
                    except Exception as e:
                        logger.error(
                            f"Unable to retrieve data for platform: {platform_handle} ({external_indentifier})"
                        )
                        logger.exception(e)
                        # raise e
            org_info = purple_api.get_organization()
            logger.info(
                f"Purple Air API Remaining Points: {org_info['remaining_points']} Consumption Rate: {org_info['consumption_rate']} API Version: {org_info['api_version']}"
            )
            if org_info["remaining_points"] < 500000:
                logger.warning(
                    f"Purple Air API remaining points is low: {org_info['remaining_points']}"
                )
            logger.info(
                f"Completed fetch_data_task in {time.perf_counter() - start_time} seconds for {platform_count} platforms"
            )

        except Exception as e:
            close_django_connections()
            raise e
        finally:
            close_django_connections()
        return_data = {
            "source": "rest",
            "platform_files_information": platform_files,
            "start_timestamp": min(
                saved_start_dates, default=default_start_date
            ).timestamp(),
            "end_timestamp": end_date.timestamp(),
            "saved_data_files": saved_data_files,
        }
        return return_data

    @task(multiple_outputs=True)
    def acquire_data(
        config_file_name: str, run_config: Dict[str, str]
    ) -> Dict[str, Any]:
        """Acquire input files and return one manifest for either supported mode."""
        if run_config["mode"] == "local":
            return list_local_files(
                run_config["directory_to_process"], Path(config_file_name)
            )

        return fetch_data_task(Path(config_file_name))

    @task()
    def normalize_headers_task(
        config_file_name: Path, uncorrected_data_files: List[Any]
    ) -> list[Any]:
        """
        #### normalize_headers_task
        Given a list of the data files, this task normalizes the header columns.

        **Inputs:** config, uncorrected_csv_data_files
        **Outputs:** list[]
        """
        try:
            start_time = time.perf_counter()
            logger.info(
                f"Starting normalize_headers_task with config file: {config_file_name}"
            )
            configuration_data = json.load(open(config_file_name))

            base_directory = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            header_corrected_directory = (
                base_directory
                / Path(Variable.get("PURPLE_AIR_WORKING_DIRECTORY"))
                / Path(Variable.get("NORMALIZED_HEADER_DIRECTORY"))
            )
            # Let's make sure the directory exists.
            header_corrected_directory.mkdir(parents=True, exist_ok=True)

            corrected_file_list = []
            org_list = []
            # Build our org and platform objects.
            for organization in configuration_data["organizations"]:
                org_list.append(Organization().from_dict(organization))

            # The file names are platform_handle-sensor_id-start_date-end_date.csv
            for file in uncorrected_data_files:
                platform_nfo = None
                file_path = Path(file)
                file_name_parts = file_path.stem.split("-")
                # The platform handle format we need is <org>.<platform name>.<platform type>. When
                # we create the filename, we replace the "." with "_" to avoid any OS/Filesystem issues.
                file_platform_handle = file_name_parts[0].replace("_", ".")
                for organization in org_list:
                    logger.info(
                        f"Check for platform: {file_platform_handle} in organization: {organization.short_name}"
                    )
                    platform_nfo = organization.get_platform(file_platform_handle)
                    if platform_nfo is None:
                        logger.error(
                            f"Platform {file_platform_handle} not found in list."
                        )
                    else:
                        break
                corrected_file = (
                    header_corrected_directory
                    / f"{file_path.stem}-unsorted-corrected.csv"
                )
                logger.info(
                    f"Reading source file: {file} Writing corrected file: {corrected_file}"
                )
                if platform_nfo:
                    try:
                        platform_file_df = pd.read_csv(file)
                        # The files aren't sorted by date/time from the API. We'll do that here.
                        platform_file_df["DateTimeStamp"] = pd.to_datetime(
                            platform_file_df["time_stamp"],
                            # 2026-07-22T13:23:54Z
                            format="%Y-%m-%dT%H:%M:%SZ",
                        )
                        platform_file_df.sort_values(by="DateTimeStamp", inplace=True)
                        platform_file_df.drop(columns="DateTimeStamp", inplace=True)
                        # Now we'll normalize the column names.
                        pa_columns = platform_file_df.columns.to_list()
                        normalized_header_name = normalize_header(
                            pa_columns, platform_nfo
                        )
                        # normalized_header_name = [normalize_header(pa_col, platform_nfo) for pa_col in pa_columns]
                        platform_file_df.to_csv(
                            corrected_file,
                            index=False,
                            float_format="%.2f",
                            header=normalized_header_name,
                        )

                    except Exception as e:
                        logger.exception(e)
                    else:
                        corrected_file_list.append(str(corrected_file))

                """   
                with open(file, "r") as csv_file_obj:
                    csv_reader = csv.reader(csv_file_obj)
                    with open(corrected_file, "w") as corrected_file_obj:
                        csv_writer = csv.writer(corrected_file_obj)
                        for row_number, row in enumerate(csv_reader):
                            if row_number == 0:
                                corrected_header = normalize_header(row, platform_nfo)
                                csv_writer.writerow(corrected_header)
                            else:
                                csv_writer.writerow(row)
                """
        except Exception as e:
            raise e
        logger.info(
            f"Completed normalize_headers_task in {time.perf_counter() - start_time} seconds"
        )
        return corrected_file_list

    @task()
    def qaqc_task(config: {}, saved_data: []) -> []:
        """
        #### qaqc_task

        Using the saved_data CSV file list, this task performs the QAQC functions configured in the "qaqc" section of
        the JSON configuration file. It will then add the qaqcd flag results into new columns in the dataframe and then
        save the qaqcd CSV files.

        **Inputs:** config, uncorrected_csv_data_files
        **Outputs:** list[]
        """
        qaqc_directory = config.get("qaqc_data_directory", None)
        qc_config = CONFIG.get("qaqc", None)["config"]
        if qaqc_directory is not None:
            qaqc_directory = Path(qaqc_directory)
            qaqc_directory.mkdir(parents=True, exist_ok=True)
        else:
            raise Exception("qaqc directory not specified")
        qc = QcConfig(qc_config)
        qaqcd_files = []
        for data_file in saved_data:
            logger.info(f"Starting qaqc_task on file: {data_file}")
            try:
                test_df = pd.read_csv(data_file)

                # The survey data is not a flat file format, so we have to use the key to get the row we want,
                # then we use the numeric field.
                p_df = PandasStream(test_df)
                runner = list(p_df.run(qc))
                results = collect_results(runner, how="list")

                # We want to create a new data frame with our QCQC results.
                for result in results:
                    test_df[f"F_{result.stream_id}"] = result.results

                src_path = Path(data_file)
                qaqc_filename = qaqc_directory / f"{src_path.name}-qaqc.csv"
                logger.info(f"Writing qaqc file: {qaqc_filename}")
                test_df.to_csv(qaqc_filename, index=False)
                # Now we save the QAQCd data records to file.
                qaqcd_files.append(str(qaqc_filename))
            except Exception as e:
                raise e
        return qaqcd_files

    @task()
    def save_to_database_task(run_label: str, config_file_name: Path, file_list: []):
        # Grab the database connection parameters from the Airflow variables.
        PURPLEAIR_TASK_LOG_INSERTS = Variable.get(
            "PURPLEAIR_TASK_LOG_INSERTS", deserialize_json=True, default=0
        )
        PURPLEAIR_BULK_INSERT_FILE_SIZE = Variable.get(
            "PURPLEAIR_BULK_INSERT_FILE_SIZE", deserialize_json=True, default=1000000
        )
        PURPLEAIR_CHUNK_SIZE = Variable.get(
            "PURPLEAIR_CHUNK_SIZE", deserialize_json=True, default=1000
        )
        try:
            setup_django()

            from platforms_app.models import Multi_obs

            def flush_pending_records():
                nonlocal attempted_records

                if not pending_records:
                    return

                count = len(pending_records)
                with transaction.atomic():
                    Multi_obs.objects.bulk_create(
                        pending_records,
                        batch_size=count,
                        ignore_conflicts=True,
                    )

                attempted_records += count
                pending_records.clear()

            # Build our org and platform objects.
            organizations_setup = load_config_file(config_file_name)

            batch_size = max(1, int(PURPLEAIR_CHUNK_SIZE))

            for file in file_list:
                logger.info(f"Processing file: {file} into the database")
                file_path = Path(file)
                file_name_parts = file_path.stem.split("-")
                # The platform handle format we need is <org>.<platform name>.<platform type>. When
                # we create the filename, we replace the "." with "_" to avoid any OS/Filesystem issues.
                file_platform_handle = file_name_parts[0].replace("_", ".")

                platform_nfo = None
                for organization_nfo in organizations_setup:
                    platform_nfo = organization_nfo.get_platform(file_platform_handle)
                    if platform_nfo is not None:
                        break
                if platform_nfo is not None:
                    with open(file_path, "r") as csv_file_obj:
                        file_start_time = time.perf_counter()
                        row_entry_date = datetime.now()
                        csv_reader = csv.DictReader(csv_file_obj)
                        duplicate_row_count = 0
                        insert_exception_count = 0
                        pending_records = []
                        attempted_records = 0
                        invalid_value_count = 0

                        logged_missed_observations = set()
                        # Build a list of the observations that should be in the file.
                        active_observations = [
                            (f"{obs.target_obs}_{obs.s_order}", obs)
                            for obs in platform_nfo.obs_map
                            if obs.target_active == 1
                        ]
                        for row_ndx, row in enumerate(csv_reader):
                            m_date = row["m_date"]

                            for column_name, obs_info in active_observations:
                                if column_name not in row:
                                    if column_name not in logged_missed_observations:
                                        """
                                        logger.warning(
                                            "Column %s not found in row %s of %s",
                                            column_name,
                                            row_ndx,
                                            file,
                                        )
                                        """
                                        logged_missed_observations.add(column_name)

                                    continue

                                try:
                                    raw_value = row[column_name]
                                    val = float(raw_value)
                                except (ValueError, TypeError) as e:
                                    logger.error(
                                        f"Unable to process column: {column_name}  Value: {row[column_name]} Row: {row}({row_ndx})"
                                    )
                                    logger.exception(e)

                                    continue
                                # Build the records for the bulk insert.
                                # logger.debug(
                                #    f"Adding {row_entry_date} {platform_nfo.platform_handle} {column_name} {m_date} {val}")
                                pending_records.append(
                                    Multi_obs(
                                        row_entry_date=row_entry_date,
                                        platform_handle=platform_nfo.platform_handle,
                                        m_date=m_date,
                                        m_value=val,
                                        sensor_id_id=obs_info.sensor_id,
                                        m_type_id_id=obs_info.m_type_id,
                                        m_lon=platform_nfo.longitude,
                                        m_lat=platform_nfo.latitude,
                                    )
                                )
                                if len(pending_records) >= batch_size:
                                    flush_pending_records()
                                if row_ndx and row_ndx % 10 == 0:
                                    logger.info(
                                        f"Prepared {row_ndx} CSV rows from {file} in {time.perf_counter() - file_start_time}",
                                    )

                        flush_pending_records()
                        if attempted_records:
                            logger.info(
                                f"Finished {file}: attempted {attempted_records} observations; invalid values {invalid_value_count}; "
                                f"elapsed {time.perf_counter() - file_start_time}",
                            )
                        else:
                            logger.warning(
                                f"No observations found in {file}",
                            )
                else:
                    logger.error(f"Platform {file_platform_handle} not found in list.")
        except Exception as e:
            close_django_connections()
            raise e
        finally:
            close_django_connections()

    @task()
    def ancillary_calculations_epa_corrected(
        config_file_name: Path,
        start_timestamp: float,
        end_timestamp: float,
        platform_files_information: dict,
        source: str,
        dag_run=None,
    ) -> list[Any]:
        start_proc_time = time.perf_counter()

        # Create the datetime object from the timestamps.
        start_date_time = datetime.fromtimestamp(start_timestamp, tz=pytz.utc)
        end_date_time = datetime.fromtimestamp(end_timestamp, tz=pytz.utc)

        logger.info(
            f"Starting ancillary_calculations_epa_corrected with config file: {config_file_name} "
            f"Start: {start_date_time} End: {end_date_time}"
        )
        try:
            base_directory = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            epa_corrected_directory = (
                base_directory
                / Path(Variable.get("PURPLE_AIR_WORKING_DIRECTORY"))
                / Path(Variable.get("EPA_CORRECTED_DIRECTORY"))
            )
            # Let's make sure the directory exists.
            epa_corrected_directory.mkdir(parents=True, exist_ok=True)

            organizations_setup = load_config_file(config_file_name)

            corrected_file_list = []

            setup_django()

            from platforms_app.models import Multi_obs

            def platform_query_intervals(platform, platform_fetch_info):
                """
                Returns a list of tuples containing start and end date times for querying data for a given platform.
                We want to start from the last interval in the database.
                """
                resume_from = None
                if (
                    source == "rest"
                    and dag_run is not None
                    and (dag_run.run_type in ["scheduled", "manual"])
                ):
                    corrected_sensor = platform.obs_map.get_by_target(
                        "pm2.5_EPAc", s_order=1
                    )
                    if corrected_sensor is not None:
                        last_window_start = (
                            Multi_obs.objects.filter(
                                platform_handle=platform.platform_handle,
                                sensor_id=corrected_sensor.sensor_id,
                                m_type_id=corrected_sensor.m_type_id,
                                m_date__isnull=False,
                            )
                            .order_by("-m_date")
                            .values_list("m_date", flat=True)
                            .first()
                        )
                        if last_window_start is not None:
                            # Corrected observations are stored with the window's start time.
                            resume_from = last_window_start + timedelta(minutes=15)

                ranges = []
                for entry in sorted(
                    platform_fetch_info, key=lambda entry: entry["start_timestamp"]
                ):
                    start = pd.Timestamp(
                        entry["start_timestamp"], unit="s", tz="UTC"
                    ).floor("15min")
                    end = pd.Timestamp(
                        entry["end_timestamp"], unit="s", tz="UTC"
                    ).floor("15min")
                    if resume_from is not None:
                        start = min(start, resume_from)
                        resume_from = None
                    if start >= end:
                        continue
                    # Replay files can overlap or cover separate periods.
                    if ranges and start <= ranges[-1][1]:
                        ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
                    else:
                        ranges.append((start, end))

                yield from ranges

            # These are the columns we want to calculate the EPA correction. It is a list of
            # tuples that consist of column names and their sensor order. The older Purple Air monitors
            # won't have the sensor order 2 parameters.
            epa_corrected_columns = ["relative_humidity", "pm2.5_cf_1"]
            # Raw readings arrive every 2 minutes within each 15-minute window.
            min_valid_readings = ceil(0.75 * 15 / 2)
            for organization in organizations_setup:
                for platform in organization.platforms:
                    platform_handle = platform.platform_handle
                    platform_fetch_info = platform_files_information.get(
                        platform_handle, []
                    )
                    if not platform_fetch_info:
                        logger.warning(
                            f"No platform fetch info found for platform: {platform_handle}"
                        )
                        continue
                    skipped_intervals = 0
                    missing_pm25 = 0
                    missing_humidity = 0
                    for start_date_time, end_date_time in platform_query_intervals(
                        platform, platform_fetch_info
                    ):
                        logger.info(
                            "Querying EPA inputs for %s from %s up to %s",
                            platform_handle,
                            start_date_time,
                            end_date_time,
                        )

                        # These are the columns ids we want to retrieve from the database.
                        query_obs = [
                            obs
                            for obs in platform.observations
                            if obs["target_obs"] in epa_corrected_columns
                        ]
                        column_name_mapping = dict(
                            [
                                (
                                    obs["sensor_id"],
                                    f"{obs['target_obs']}_{obs['s_order']}",
                                )
                                for obs in query_obs
                            ]
                        )
                        required_type_ids = [obs["m_type_id"] for obs in query_obs]
                        required_sensor_ids = [obs["sensor_id"] for obs in query_obs]
                        try:
                            obs_recs = Multi_obs.objects.filter(
                                platform_handle=platform_handle,
                                m_date__gte=start_date_time,
                                m_date__lt=end_date_time,
                                m_type_id__in=required_type_ids,
                                sensor_id__in=required_sensor_ids,
                            ).values(
                                "platform_handle",
                                "m_date",
                                "m_value",
                                "sensor_id",
                                "m_type_id",
                            )
                        except Exception as e:
                            logger.exception(e)
                            raise e
                        if len(obs_recs):
                            df = pd.DataFrame.from_records(obs_recs)
                            df["m_date"] = pd.to_datetime(
                                df["m_date"],
                                utc=True,
                                errors="coerce",
                            )

                            df["m_value"] = pd.to_numeric(
                                df["m_value"],
                                errors="coerce",
                            ).replace([np.inf, -np.inf], np.nan)

                            # Translate each sensor ID into its output column name.
                            df["measurement_name"] = df["sensor_id"].map(
                                column_name_mapping
                            )
                            df["window_start"] = df["m_date"].dt.floor("15min")
                            df["window_end"] = df["window_start"] + pd.Timedelta(
                                minutes=15
                            )
                            file_platform_handle = platform_handle.replace(".", "_")
                            initial_output_file = epa_corrected_directory / (
                                f"{file_platform_handle}-{platform.properties['external_identifier']}-"
                                f"{start_date_time.strftime('%Y%m%dT%H%M%S')}-"
                                f"{end_date_time.strftime('%Y%m%dT%H%M%S')}-initial-query.csv"
                            )
                            try:
                                logger.info(f"Writing to file: {initial_output_file}")
                                df.to_csv(initial_output_file, index=False)
                            except Exception as e:
                                logger.error(
                                    f"Error writing to file: {initial_output_file}"
                                )
                                logger.exception(e)

                            # Create the means for the columns.
                            interval_sensor_means = df.groupby(
                                [
                                    "platform_handle",
                                    "window_start",
                                    "window_end",
                                    "measurement_name",
                                ],
                                as_index=False,
                            ).agg(
                                interval_mean=("m_value", "mean"),
                                sample_count=("m_value", "count"),
                            )
                            insufficient_samples = (
                                interval_sensor_means["sample_count"]
                                < min_valid_readings
                            )
                            interval_sensor_means.loc[
                                insufficient_samples, "interval_mean"
                            ] = np.nan
                            interval_values = (
                                interval_sensor_means.pivot(
                                    index=[
                                        "platform_handle",
                                        "window_start",
                                        "window_end",
                                    ],
                                    columns="measurement_name",
                                    values="interval_mean",
                                )
                                .reset_index()
                                .rename_axis(columns=None)
                            )
                            interval_counts = (
                                interval_sensor_means.pivot(
                                    index=[
                                        "platform_handle",
                                        "window_start",
                                        "window_end",
                                    ],
                                    columns="measurement_name",
                                    values="sample_count",
                                )
                                .add_suffix("_count")
                                .reset_index()
                                .rename_axis(columns=None)
                            )

                            intervals = interval_values.merge(
                                interval_counts,
                                on=[
                                    "platform_handle",
                                    "window_start",
                                    "window_end",
                                ],
                                how="left",
                            )
                            intervals_output_file = epa_corrected_directory / (
                                f"{file_platform_handle}-{platform.properties['external_identifier']}-"
                                f"{start_date_time.strftime('%Y%m%dT%H%M%S')}-"
                                f"{end_date_time.strftime('%Y%m%dT%H%M%S')}-intervals.csv"
                            )
                            try:
                                logger.info(f"Writing to file: {intervals_output_file}")
                                intervals.to_csv(intervals_output_file, index=False)
                            except Exception as e:
                                logger.error(
                                    f"Error writing to file: {intervals_output_file}"
                                )
                                logger.exception(e)

                            channel_means = intervals.reindex(
                                columns=[
                                    "pm2.5_cf_1_1",
                                    "relative_humidity_1",
                                    "pm2.5_cf_1_2",
                                    "relative_humidity_2",
                                ]
                            ).replace([np.inf, -np.inf], np.nan)
                            no_pm25 = channel_means["pm2.5_cf_1_1"].isna()
                            no_humidity = channel_means["relative_humidity_1"].isna()
                            skip = no_pm25 | no_humidity
                            skipped_intervals += skip.sum()
                            missing_pm25 += no_pm25.sum()
                            missing_humidity += no_humidity.sum()
                            intervals = intervals.loc[~skip].copy()
                            if intervals.empty:
                                continue

                            corrections = []
                            valid_inputs = channel_means.loc[~skip].itertuples(
                                index=False, name=None
                            )
                            for pm25_a, humidity_a, pm25_b, humidity_b in valid_inputs:
                                corrections.append(
                                    apply_epa_correction(
                                        pm25_a,
                                        humidity_a,
                                        pm25_b if pd.notna(pm25_b) else None,
                                        humidity_b if pd.notna(humidity_b) else None,
                                    )
                                )
                            intervals["pm2.5_EPAc_1"] = corrections
                            intervals["pm2.5_EPAc_1"] = intervals["pm2.5_EPAc_1"].round(
                                1
                            )
                            # We want the m_date to be the window start columns
                            intervals["m_date"] = intervals["window_start"]
                            # Now, let's drop columns from the data frame we don't want saved in the file.
                            # relative_humidity_2 and pm2.5_cf_1_2 along with the count columns might not exist, so we set
                            # errors = ignore
                            intervals.drop(
                                columns=[
                                    "window_start",
                                    "window_end",
                                    "pm2.5_cf_1_1",
                                    "pm2.5_cf_1_2",
                                    "relative_humidity_1",
                                    "relative_humidity_2",
                                    "pm2.5_cf_1_1_count",
                                    "pm2.5_cf_1_2_count",
                                    "relative_humidity_1_count",
                                    "relative_humidity_2_count",
                                ],
                                inplace=True,
                                errors="ignore",
                            )
                            file_platform_handle = platform_handle.replace(".", "_")
                            output_file = epa_corrected_directory / (
                                f"{file_platform_handle}-{platform.properties['external_identifier']}-"
                                f"{start_date_time.strftime('%Y%m%dT%H%M%S')}-"
                                f"{end_date_time.strftime('%Y%m%dT%H%M%S')}.csv"
                            )
                            try:
                                logger.info(f"Writing to file: {output_file}")
                                intervals.to_csv(output_file, index=False)

                                corrected_file_list.append(str(output_file))
                            except Exception as e:
                                logger.error(f"Error writing to file: {output_file}")
                                logger.exception(e)
                    if skipped_intervals:
                        logger.warning(
                            "Skipped %d EPA intervals for %s (minimum %d valid readings per measurement). "
                            "Channel A had no qualifying mean for PM2.5 in %d intervals and humidity in %d.",
                            skipped_intervals,
                            platform_handle,
                            min_valid_readings,
                            missing_pm25,
                            missing_humidity,
                        )
        except Exception as e:
            raise e

        logger.info(
            f"Finished ancillary_calculations_epa_corrected in {time.perf_counter() - start_proc_time} seconds"
        )

        return corrected_file_list

    @task()
    def ancillary_calculations_aqi(
        config_file_name: Path,
        epa_corrected_file_list: list[Any],
        start_timestamp: float,
        end_timestamp: float,
        source: str,
    ) -> list[Any]:
        start_proc_time = time.perf_counter()
        aqi_data_files = []
        latest_aqi_by_platform = {}
        min_valid_readings = ceil(0.80 * 96)  # 96 quarter-hour readings in 24 hours
        # Create the datetime object from the timestamps.
        start_date_time = datetime.fromtimestamp(start_timestamp, tz=pytz.utc)
        end_date_time = datetime.fromtimestamp(end_timestamp, tz=pytz.utc)

        logger.info(
            f"Starting ancillary_calculations_aqi with config file: {config_file_name} "
            f"Start: {start_date_time} End: {end_date_time}"
        )
        # Checking if we have a new hour.
        try:
            base_directory = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            aqi_directory = (
                base_directory
                / Path(Variable.get("PURPLE_AIR_WORKING_DIRECTORY"))
                / Path(Variable.get("AQI_DIRECTORY"))
            )
            # Let's make sure the directory exists.
            aqi_directory.mkdir(parents=True, exist_ok=True)

            organizations_setup = load_config_file(config_file_name)
            setup_django()

            from platforms_app.models import Multi_obs

            # We want to get the first and last date for the file, we then use that
            # to query the database.
            for epa_corrected_file in epa_corrected_file_list:
                epa_df = pd.read_csv(epa_corrected_file)

                epa_df["m_date"] = pd.to_datetime(
                    epa_df["m_date"],
                    utc=True,
                    errors="coerce",
                )

                target_dates = epa_df["m_date"].dropna()
                if target_dates.empty:
                    continue
                end_row = target_dates.max()
                platform_handle = epa_df["platform_handle"].iloc[0]
                file_stem = Path(epa_corrected_file).stem
                for organization in organizations_setup:
                    platform = organization.get_platform(platform_handle)
                    if platform is None:
                        continue
                    corrected_sensor = platform.obs_map.get_by_target(
                        "pm2.5_EPAc", s_order=1
                    )
                    if corrected_sensor is None:
                        continue
                    first_target = target_dates.min()
                    next_aqi = None
                    if source == "rest":
                        if platform_handle not in latest_aqi_by_platform:
                            aqi_sensor = platform.obs_map.get_by_target(
                                "pm2.5_aqi", s_order=1
                            )
                            latest_aqi = None
                            if aqi_sensor is not None:
                                latest_aqi = (
                                    Multi_obs.objects.filter(
                                        platform_handle=platform_handle,
                                        sensor_id=aqi_sensor.sensor_id,
                                        m_type_id=aqi_sensor.m_type_id,
                                        m_date__isnull=False,
                                        m_value__isnull=False,
                                    )
                                    .order_by("-m_date")
                                    .values_list("m_date", flat=True)
                                    .first()
                                )
                            latest_aqi_by_platform[platform_handle] = latest_aqi
                        latest_aqi = latest_aqi_by_platform[platform_handle]
                        if latest_aqi is not None:
                            next_aqi = latest_aqi + timedelta(minutes=15)
                            if next_aqi > end_row:
                                continue
                            if next_aqi < first_target:
                                logger.info(
                                    "Filling AQI gap for %s from %s to %s",
                                    platform_handle,
                                    next_aqi,
                                    first_target,
                                )
                            first_target = next_aqi
                    start_row = first_target - timedelta(hours=24)
                    try:
                        logger.info(
                            "Querying EPA readings for %s after %s through %s",
                            platform_handle,
                            start_row,
                            end_row,
                        )

                        obs_recs = (
                            Multi_obs.objects.filter(
                                platform_handle=platform_handle,
                                m_date__gt=start_row,
                                m_date__lte=end_row,
                                m_type_id=corrected_sensor.m_type_id,
                                sensor_id=corrected_sensor.sensor_id,
                            )
                            .values("platform_handle", "m_date", "m_value")
                            .order_by("m_date")
                        )
                    except Exception as e:
                        logger.exception(e)
                        raise e
                    if len(obs_recs):
                        logger.info(
                            f"Retrieved {len(obs_recs)} records from the database for {platform_handle}"
                        )
                        df = pd.DataFrame.from_records(obs_recs)
                        df["m_date"] = pd.to_datetime(
                            df["m_date"],
                            utc=True,
                            errors="coerce",
                        )
                        df = df.set_index("m_date").sort_index()
                        df["m_value"] = pd.to_numeric(
                            df["m_value"],
                            errors="coerce",
                        )
                        initial_output_file = (
                            aqi_directory / f"{file_stem}-initial-query.csv"
                        )
                        try:
                            logger.info(f"Writing to file: {initial_output_file}")
                            df.to_csv(initial_output_file, index=True)
                        except Exception as e:
                            logger.error(
                                f"Error writing to file: {initial_output_file}"
                            )
                            logger.exception(e)

                        # Now let's do the calculations. We do a rolling 24 hour mean calculation on the
                        # 15 minute EPA corrected data.
                        rolling_mean = (
                            df["m_value"]
                            .rolling(
                                window="24h",
                                min_periods=min_valid_readings,
                                closed="right",
                            )
                            .mean()
                        )

                        if next_aqi is not None:
                            output_dates = rolling_mean.index >= next_aqi
                        else:
                            output_dates = rolling_mean.index.isin(target_dates)
                        rolling_mean = rolling_mean[output_dates]
                        rolling_df = pd.DataFrame(
                            {
                                "platform_handle": platform_handle,
                                "m_date": rolling_mean.index,
                                "pm2.5_24_hour_mean": rolling_mean.values,
                            }
                        )
                        rolling_df = rolling_df.dropna(subset=["pm2.5_24_hour_mean"])
                        rolling_df["pm2.5_aqi_1"] = rolling_df[
                            "pm2.5_24_hour_mean"
                        ].apply(calculate_aqi)
                        aqi_output_file = aqi_directory / f"{file_stem}-aqi.csv"
                        try:
                            logger.info(f"Writing to file: {aqi_output_file}")
                            rolling_df.to_csv(aqi_output_file, index=False)
                            aqi_data_files.append(str(aqi_output_file))
                            if source == "rest" and not rolling_df.empty:
                                latest_aqi_by_platform[platform_handle] = rolling_df[
                                    "m_date"
                                ].max()
                        except Exception as e:
                            logger.error(f"Error writing to file: {aqi_output_file}")
                            logger.exception(e)

        except Exception as e:
            raise e
        logger.info(
            f"Finished ancillary_calculations_aqi in {time.perf_counter() - start_proc_time} seconds"
        )
        return aqi_data_files

    @task()
    def archive_task(config_file_name: Path):
        try:
            archive_directory = Path(
                Variable.get("ARCHIVE_DIRECTORY", default="./")
            ) / Variable.get("PURPLE_AIR_WORKING_DIRECTORY", default="purple_air")
            # Make sure the directory exists.
            archive_directory.mkdir(parents=True, exist_ok=True)

            base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./")) / Path(
                Variable.get("PURPLE_AIR_WORKING_DIRECTORY")
            )

            archive_time = datetime.now()
            zipped_file = (
                archive_directory / f"{archive_time.strftime('%Y%m%d_%H%M%S')}.zip"
            )
            zip_directory_relative(base_dir, zipped_file, True)
            destination_archive_zip = (
                archive_directory / f"{archive_time.strftime('%Y-%m-%d')}.zip"
            )
            add_to_archive_zip(zipped_file, destination_archive_zip)
            logger.info(f"Finished archiving files in {zipped_file}")

            logger.info("Completed archiving data files.")
        except Exception as e:
            logger.exception(e)
            raise e
        return

    def normalize_header(row: [], platform_nfo: Platform) -> []:
        corrected_header = []
        for column in row:
            if column == "time_stamp":
                corrected_header.append("m_date")
            else:
                obs_record = platform_nfo.obs_map.get_by_source(column)
                corrected_column = column
                if obs_record is not None:
                    corrected_column = f"{obs_record.target_obs}_{obs_record.s_order}"
                corrected_header.append(corrected_column)
        return corrected_header

    def get_requests_verify(ccrab_url):
        value = os.getenv("CCRAB_API_VERIFY")
        if value is None or value.strip() == "":
            parsed_url = urlparse(ccrab_url)
            if parsed_url.scheme == "https" and parsed_url.hostname in {
                "localhost",
                "127.0.0.1",
                "::1",
            }:
                return False
            return True

        normalized = value.strip().lower()
        if normalized in {"0", "false", "no", "off"}:
            return False
        if normalized in {"1", "true", "yes", "on"}:
            return True
        return value

    def round_down_dt(dt, round_to):
        delta = timedelta(minutes=round_to)
        return datetime.min + math_floor((dt - datetime.min) / delta) * delta

    configuration_file_path = get_configuration()

    # Resolve the mode at task runtime, then produce the same manifest shape for
    # either locally supplied files or files fetched from the PurpleAir API.
    run_config = decide_mode()
    run_manifest = acquire_data(configuration_file_path, run_config)
    csv_files_to_process = run_manifest["saved_data_files"]

    # We want to correct the headers from the Purple Air fields to our normalized names.
    normalized_header_data_files = normalize_headers_task(
        configuration_file_path, csv_files_to_process
    )

    # qaqcd_data = qaqc_task(CONFIG, normalized_header_data_files)
    initial_data_save_to_database = save_to_database_task.override(
        task_id="save_initial_data"
    )("initial_data_save", configuration_file_path, normalized_header_data_files)

    epa_corrected_data_files = ancillary_calculations_epa_corrected(
        configuration_file_path,
        run_manifest["start_timestamp"],
        run_manifest["end_timestamp"],
        run_manifest["platform_files_information"],
        run_manifest["source"],
    )

    epa_corrected_data_save_to_database = save_to_database_task.override(
        task_id="save_ancillary_data"
    )(
        "ancillary_calculations_data_save",
        configuration_file_path,
        epa_corrected_data_files,
    )

    aqi_data_files = ancillary_calculations_aqi(
        configuration_file_path,
        epa_corrected_data_files,
        run_manifest["start_timestamp"],
        run_manifest["end_timestamp"],
        run_manifest["source"],
    )
    aqi_data_save_to_database = save_to_database_task.override(task_id="save_aqi_data")(
        "aqi_calculations_data_save", configuration_file_path, aqi_data_files
    )

    archive = archive_task(configuration_file_path)

    # These are control dependencies: neither downstream task consumes the
    # upstream task's return value, so TaskFlow cannot infer them from arguments.
    initial_data_save_to_database >> epa_corrected_data_files
    epa_corrected_data_save_to_database >> aqi_data_files
    aqi_data_save_to_database >> archive


purple_air_processing()
