import os
import logging
import pendulum
import csv
import time

from airflow.sdk import dag, task, Variable, get_current_context
from airflow.providers.smtp.notifications.smtp import send_smtp_notification
from typing import Dict, Any
from pathlib import Path
from urllib.parse import urlparse
import json
import ijson
from datetime import datetime, timedelta
from html import escape
import pytz

from django.db import transaction

from datautilities.ccrab_api.client import CCRABAuthenticationError, CCRABRestClient
from datautilities.tsi_api.client import TSIExternalAPIClient, CSV_ACCEPT, JSON_ACCEPT, FLAT_TELEMETRY_FIELDS

from packages.data_utilities import data_gap_check, load_config_file, notify_processing_failures
from packages.django_setup import setup_django, close_django_connections
from packages.archiving import zip_directory_relative, add_to_archive_zip

from observationsdatabase.xenia_obs_map import Organization, Platform
from ioos_qc.config import QcConfig
from ioos_qc.streams import PandasStream
from ioos_qc.results import CollectedResult, collect_results
import pandas as pd
#REMOTE_DEBUG = Variable.get("REMOTE_DEBUG", default=False)
REMOTE_DEBUG=False
if REMOTE_DEBUG:
    import pydevd_pycharm

    pydevd_pycharm.settrace("host.docker.internal", port=5678, stdout_to_server=True, stderr_to_server=True)


logger = logging.getLogger(__name__)
logger.setLevel(logging.NOTSET)

default_args = {
    "owner": "airflow",
    "email": ["ChiefDan@gmail.com"],
    "email_on_failure": True,
    "email_on_retry": False,
    "start_date": pendulum.datetime(2026, 1, 1, tz="UTC"),
}

@dag(
    dag_id="tsi_processing",
    schedule=None,
    max_active_runs=1,
    catchup=False,
    tags=["tsi","ccrab"],
    default_args=default_args,
)
def tsi_processing():


    @task()
    def get_configuration() -> str:
        try:

            #maybe_attach_debugger()

            logger.info("Retrieving configuration")
            base_directory = Path(Variable.get("BASE_PROCESSING_DIRECTORY")) / Path(Variable.get("TSI_WORKING_DIRECTORY")) / Path(Variable.get("CONFIGURATION_DIRECTORY"))
            logger.info(f"Base directory: {base_directory}")
            #Make sure out destination directory exists.
            base_directory.mkdir(parents=True, exist_ok=True)
            config_file_path = base_directory / "tsi_config.json"
            ccrab_base_url = Variable.get("CCRAB_API_URL", None)
            ccrab_api = CCRABRestClient(base_url=ccrab_base_url,
                                        verify=get_requests_verify(ccrab_base_url)
                                        )
            ccrab_user = Variable.get("CCRAB_API_USERNAME", None)
            ccrab_pwd = Variable.get("CCRAB_API_USER_PASSWORD", None)
            #Get the access token to use for the API calls.
            try:
                ccrab_token = ccrab_api.obtain_token(username=ccrab_user, password=ccrab_pwd)
            except CCRABAuthenticationError as e:
                logger.error(
                    f"Unable to authenticate with CCRAB API. Attempting to create a new token."
                )
                ccrab_api.register_user(username=ccrab_user, password=ccrab_pwd)
            organizations_setup = ccrab_api.platform_configuration(data_source='tsi_blue_sky')
            json.dump(organizations_setup, open(config_file_path, "w"))
        except Exception as e:
            logger.exception(e)
            raise e
        return str(config_file_path)

    @task()
    def decide_mode() -> Dict[str, str]:
        """
        #### decide_mode task

        Decide whether to run 'rest' or 'local' mode.
        mode can be provided as DAG conf, Airflow Variable, or left None to run 'auto' detection.
        Returns a small config dict with resolved_mode and useful paths.

        **Inputs:** None
        **Outputs:** dict
        """
        base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
        local_path = base_dir / Path(Variable.get("TSI_WORKING_DIRECTORY")) / Path(Variable.get("RAW_DATA_DIRECTORY"))
        requested = Variable.get("TSI_PIPELINE_MODE", "auto").lower()

        assert requested in ("auto", "local", "rest"), "mode must be 'auto', 'local', or 'rest'"

        local_path.mkdir(parents=True, exist_ok=True)

        # TSI fetches are retained as JSON until headers are normalized.
        if requested == "auto":
            found = list(local_path.glob("*.json"))
            resolved_mode = "local" if len(found) > 0 else "rest"
        else:
            resolved_mode = requested

        return {"mode": resolved_mode, "directory_to_process": str(local_path)}

    def list_local_files(local_directory: str) -> Dict[str, Any]:
        """
        #### list_local_files helper

        Build a run manifest from raw TSI JSON files in the local directory.

        **Inputs:** local_directory
        **Outputs:** run manifest
        """
        data_directory = Path(local_directory)
        local_json_files = sorted(data_directory.glob("*.json"))
        if not local_json_files:
            raise FileNotFoundError(f"No JSON files found in {data_directory}")

        start_dates = []
        end_dates = []
        for file_path in local_json_files:
            file_name_parts = file_path.stem.split("-")
            try:
                start = datetime.strptime(file_name_parts[-2], "%Y%m%dT%H%M%S")
                end = datetime.strptime(file_name_parts[-1], "%Y%m%dT%H%M%S")
                start_dates.append(pytz.utc.localize(start))
                end_dates.append(pytz.utc.localize(end))
            except (IndexError, ValueError) as exc:
                raise ValueError(
                    f"Unable to determine the processing interval from local file name: {file_path.name}"
                ) from exc

        return {
            "source": "local",
            "saved_data_files": [str(file_path) for file_path in local_json_files],
            "start_timestamp": min(start_dates).timestamp(),
            "end_timestamp": max(end_dates).timestamp(),
        }

    def fetch_data_task(config_file_name: Path) -> Dict[str, Any]:
        """
        #### fetch_data_task task
        Using the TSI API, this task retrieves the data for the platforms setup in the JSON config.

        **Inputs:** config
        **Outputs:** list[]
        """
        saved_start_dates = []
        saved_data_files = []
        failures = []
        try:
            start_time = time.perf_counter()
            logger.info(f"Starting fetch_data_task with config file: {config_file_name}")

            setup_django()
            from platforms_app.models import Multi_obs

            configuration_data = json.load(open(config_file_name))
            org_list = []
            #Build our org and platform objects.
            for organization in configuration_data['organizations']:
                org_list.append(Organization().from_dict(organization))

            base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            data_directory = base_dir / Path(Variable.get("TSI_WORKING_DIRECTORY")) / Path(Variable.get("RAW_DATA_DIRECTORY"))
            data_directory = Path(data_directory)
            data_directory.mkdir(parents=True, exist_ok=True)

            last_retrieved_record_date = Variable.get("last_retrieved_record_date", "1900-01-01 00:00:00")
            tsi_base_url = Variable.get("TSI_API_BASE_URL", None)
            tsi_client_id = Variable.get('TSI_API_CLIENT_ID', None)
            tsi_api_secret = Variable.get('TSI_API_SECRET', None)
            tsi_api = TSIExternalAPIClient(base_url=tsi_base_url,
                                           client_id=tsi_client_id,
                                           client_secret=tsi_api_secret
                                           )
            platform_count = 0

            end_date = datetime.now(pytz.utc)
            default_start_date = end_date - timedelta(hours=1)

            for organization in org_list:
                platform_handles = organization.list_platform_handles()
                platform_count += len(platform_handles)
                for platform_handle in platform_handles:
                    platform = organization.get_platform(platform_handle)
                    external_indentifier = platform.properties['external_identifier']
                    #Let's get the latest date in the database then build our start/end dates for query from there.
                    latest_m_date = (
                        Multi_obs.objects
                        .filter(
                            platform_handle=platform_handle,
                            m_date__isnull=False,
                        )
                        .order_by("-m_date")
                        .values_list("m_date", flat=True)
                        .first()
                    )
                    start_date = default_start_date
                    if latest_m_date is not None:
                        #Add a minute so we don't get the same record twice.'
                        start_date = latest_m_date.astimezone(pytz.utc) + timedelta(minutes=1)
                        #If the delta between start and end is more than 30 days, cut it to 30 days.
                        if (end_date - start_date) > timedelta(days=30):
                            start_date = end_date - timedelta(days=30)
                            logger.warning(f"Latest Date: {latest_m_date} great than 30 days. Cutting start date to {start_date} for platform {platform_handle}")

                    operation = "telemetry download"
                    try:
                        logger.info(f"Getting sensor data for sensor_index {external_indentifier} Start: {start_date}"
                                    f" End: {end_date} Fields: {FLAT_TELEMETRY_FIELDS}")

                        results = tsi_api.get_flat_telemetry(device_id=external_indentifier,
                                              start_date=start_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                              end_date=end_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                              telem=FLAT_TELEMETRY_FIELDS)
                        operation = "raw file write"
                        file_platform_handle = platform_handle.replace(".", "_")
                        output_file = data_directory / (f"{file_platform_handle}-{external_indentifier}-"
                                                              f"{start_date.strftime('%Y%m%dT%H%M%S')}-"
                                                              f"{end_date.strftime('%Y%m%dT%H%M%S')}.json")
                        logger.info(f"Writing to {output_file}")
                        try:
                            with open(output_file, "w") as out_file_obj:
                                #out_file_obj.write(results)
                                json.dump(results, out_file_obj)
                            saved_data_files.append(str(output_file))
                            saved_start_dates.append(start_date)
                            logger.info(f"Finished writing to {output_file}")

                        except Exception as e:
                            logger.error(f"Error writing to {output_file}")
                            logger.exception(e)
                            raise e
                        else:
                            #Now let's check if the data has any gaps.
                            if results == []:
                                continue
                            operation = "gap check"
                            platform_file_df = pd.read_json(output_file)
                            gaps = data_gap_check(data_frame=platform_file_df,
                                       date_time_field="timestamp",
                                       gap_threshold="15 minutes",
                                       sort_df=False)
                            if gaps.empty:
                                logger.info("No gaps found for platform %s in %s", platform_handle, output_file)
                            else:
                                msg = (
                                    f"Data gaps over 15 minutes for platform {platform_handle}\n"
                                    f"File: {output_file}\n"
                                    f"{gaps.to_string(index=False)}"
                                )
                                logger.warning(msg)
                                operation = "gap notification"
                                notifier = send_smtp_notification(
                                    from_email="terrashoredata@gmail.com",
                                    to=default_args["email"],
                                    subject=f"TSI data gap detected for {platform_handle}",
                                    html_content=f"<pre>{escape(msg)}</pre>",
                                )
                                notifier(get_current_context())

                    except Exception as e:
                        logger.exception("TSI %s failed for %s (%s)", operation, platform_handle, external_indentifier)
                        failures.append(f"{platform_handle}: {operation} failed ({type(e).__name__})")
            notify_processing_failures("acquisition", failures)
        except Exception as e:
            logger.exception(e)
            raise e

        except Exception as e:
            close_django_connections()
            raise e
        finally:
            close_django_connections()
        return_data = {
            "source": "rest",
            "start_timestamp": min(saved_start_dates, default=default_start_date).timestamp(),
            "end_timestamp": end_date.timestamp(),
            "saved_data_files": saved_data_files,
        }
        return return_data
    @task(multiple_outputs=True)
    def acquire_data(config_file_name: str, run_config: Dict[str, str]) -> Dict[str, Any]:
        """Acquire input files and return one manifest for either supported mode."""
        if run_config["mode"] == "local":
            return list_local_files(run_config["directory_to_process"])

        return fetch_data_task(Path(config_file_name))

    @task()
    def normalize_headers_task(config_file_name: Path, uncorrected_data_files: []) -> []:
        """
        #### normalize_headers_task
        Given a list of the data files, this task normalizes the header columns.

        **Inputs:** config, uncorrected_data_files
        **Outputs:** list[]
        """
        corrected_file_list = []
        failures = []

        try:
            start_time = time.perf_counter()
            logger.info(f"Starting normalize_headers_task with config file: {config_file_name}")

            configuration_data = json.load(open(config_file_name))

            base_directory = Path(Variable.get("BASE_WORKING_DIRECTORY", "./"))
            header_corrected_directory = base_directory / Path(Variable.get("TSI_WORKING_DIRECTORY")) / Path(Variable.get("NORMALIZED_HEADER_DIRECTORY"))
            corrected_file_list = []
            #Let's make sure the directory exists.
            header_corrected_directory.mkdir(parents=True, exist_ok=True)

            org_list = []
            #Build our org and platform objects.
            for organization in configuration_data['organizations']:
                org_list.append(Organization().from_dict(organization))

            #The file names are platform_handle-device_id-start_date-end_date.csv
            for data_file in uncorrected_data_files:
                file_path = Path(data_file)
                file_name_parts = file_path.stem.split("-")
                # The platform handle format we need is <org>.<platform name>.<platform type>. When
                # we create the filename, we replace the "." with "_" to avoid any OS/Filesystem issues.
                file_platform_handle = file_name_parts[0].replace("_", ".")
                for organization in org_list:
                    logger.info(
                        f"Check for platform: {file_platform_handle} in organization: {organization.short_name}")
                    platform_nfo = organization.get_platform(file_platform_handle)
                    if platform_nfo is None:
                        logger.error(f"Platform {file_platform_handle} not found in list.")
                    else:
                        break
                corrected_file = header_corrected_directory / f"{file_path.stem}-corrected.csv"
                logger.info(f"Reading source file: {data_file} Writing corrected file: {corrected_file}")
                try:
                    with open(data_file, "rb") as file_obj:
                        # Collect fields in first-seen order. A sensor may first appear mid-file.
                        source_columns = {}
                        for record in ijson.items(file_obj, "item"):
                            for column in record:
                                source_columns[column] = None

                        file_obj.seek(0)
                        with open(corrected_file, "w", newline="") as corrected_file_obj:
                            csv_writer = csv.writer(corrected_file_obj)
                            if source_columns:
                                csv_writer.writerow(normalize_header(source_columns, platform_nfo))

                            for record in ijson.items(file_obj, "item"):
                                values = []
                                for column in source_columns:
                                    values.append(record.get(column))
                                csv_writer.writerow(values)
                    corrected_file_list.append(str(corrected_file))
                except Exception as e:
                    logger.exception(e)
                    failures.append(f"{file_path.name}: {type(e).__name__}")
            notify_processing_failures("header normalization", failures)
        except Exception as e:
            logger.exception(e)
            raise e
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
        qc_config = CONFIG.get("qaqc", None)['config']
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

                #The survey data is not a flat file format, so we have to use the key to get the row we want,
                #then we use the numeric field.
                p_df = PandasStream(test_df)
                runner = list(p_df.run(qc))
                results = collect_results(runner, how="list")

                #We want to create a new data frame with our QCQC results.
                for result in results:
                    test_df[f"F_{result.stream_id}"] =result.results

                src_path = Path(data_file)
                qaqc_filename = qaqc_directory / f"{src_path.name}-qaqc.csv"
                logger.info(f"Writing qaqc file: {qaqc_filename}")
                test_df.to_csv(qaqc_filename, index=False)
                #Now we save the QAQCd data records to file.
                qaqcd_files.append(str(qaqc_filename))
            except Exception as e:
                raise e
        return qaqcd_files

    @task()
    def save_to_database_task(config_file_name: Path, file_list: []):
        TSI_LOG_INSERTS = Variable.get("TSI_LOG_INSERTS", deserialize_json=True, default=0)
        BULK_INSERT_FILE_SIZE = Variable.get("TSI_BULK_INSERT_FILE_SIZE", deserialize_json=True, default=1000000)
        CHUNK_SIZE = Variable.get("TSI_CHUNK_SIZE", deserialize_json=True, default=1000)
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

            batch_size = max(1, int(CHUNK_SIZE))
            failures = []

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
                        #Build a list of the observations that should be in the file.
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
                                        '''
                                        logger.warning(
                                            "Column %s not found in row %s of %s",
                                            column_name,
                                            row_ndx,
                                            file,
                                        )
                                        '''
                                        logged_missed_observations.add(column_name)

                                    continue

                                try:
                                    raw_value = row[column_name]
                                    val = float(raw_value)
                                except (ValueError, TypeError) as e:
                                    if raw_value not in ("", None):
                                        invalid_value_count += 1
                                    logger.error(f"Unable to process row: {row}({row_ndx}) Value: {row[column_name]}")
                                    logger.exception(e)

                                    continue
                                #Build the records for the bulk insert.
                                #logger.debug(
                                #    f"Adding {row_entry_date} {platform_nfo.platform_handle} {column_name} {m_date} {val}")
                                pending_records.append(
                                    Multi_obs(row_entry_date=row_entry_date,
                                                             platform_handle=platform_nfo.platform_handle,
                                                             m_date=m_date,
                                                             m_value=val,
                                                             sensor_id_id=obs_info.sensor_id,
                                                             m_type_id_id=obs_info.m_type_id,
                                                             m_lon=platform_nfo.longitude,
                                                             m_lat=platform_nfo.latitude)
                                )
                                if len(pending_records) >= batch_size:
                                    flush_pending_records()
                                if row_ndx and row_ndx % 10 == 0:
                                    logger.info(
                                        f"Prepared {row_ndx} CSV rows from {file} in {time.perf_counter() - file_start_time}",
                                    )

                            flush_pending_records()
                        if invalid_value_count:
                            failures.append(f"{file_path.name}: skipped {invalid_value_count} non-numeric readings")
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
                    failures.append(f"{file_path.name}: unknown platform {file_platform_handle}")
            notify_processing_failures("database saving", failures)
        except Exception as e:
            close_django_connections()
            raise e
        finally:
            close_django_connections()

    @task()
    def archive_task(config_file_name: Path) :
        try:
            archive_directory = Path(Variable.get("ARCHIVE_DIRECTORY", default="./")) / Variable.get("TSI_WORKING_DIRECTORY", default="purple_air")
            #Make sure the directory exists.
            archive_directory.mkdir(parents=True, exist_ok=True)

            base_dir = Path(Variable.get("BASE_WORKING_DIRECTORY", "./")) / Path(Variable.get("TSI_WORKING_DIRECTORY"))

            archive_time = datetime.now()
            zipped_file = archive_directory / f"{archive_time.strftime('%Y%m%d_%H%M%S')}.zip"
            zip_directory_relative(base_dir, zipped_file, True)
            destination_archive_zip = archive_directory / f"{archive_time.strftime('%Y-%m-%d')}.zip"
            add_to_archive_zip(zipped_file, destination_archive_zip)
            logger.info(f"Finished archiving files in {zipped_file}")


            logger.info(f"Completed archiving data files.")
        except Exception as e:
            logger.exception(e)
            raise e
        return

    def normalize_header(row: {}, platform_nfo: Platform) -> []:
        corrected_header = []
        for column in list(row.keys()):
            if column.lower() == "timestamp":
                corrected_header.append("m_date")
            else:
                obs_record = platform_nfo.obs_map.get_by_source(column)
                if obs_record is not None:
                    corrected_column = column
                    if obs_record is not None:
                        corrected_column = f"{obs_record.target_obs}_{obs_record.s_order}"
                    corrected_header.append(corrected_column)
                else:
                    corrected_header.append(column)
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


    configuration_file_path = get_configuration()

    # Resolve the mode at task runtime, then produce one manifest regardless of source.
    run_config = decide_mode()
    run_manifest = acquire_data(configuration_file_path, run_config)
    csv_files_to_process = run_manifest["saved_data_files"]

    #We want to correct the headers from the Purple Air fields to our normalized names.
    normalized_header_data_files = normalize_headers_task(configuration_file_path, csv_files_to_process)

    #qaqcd_data = qaqc_task(CONFIG, normalized_header_data_files)
    save_to_database = save_to_database_task(configuration_file_path, normalized_header_data_files)

    archive = archive_task(configuration_file_path)

    configuration_file_path >> run_manifest >> save_to_database >> archive

tsi_processing()
