import logging
import os
from datetime import datetime,timedelta
from pathlib import Path

import pendulum
from airflow.sdk import Variable, dag, task
from packages.archiving import zip_directory_relative
from packages.data_utilities import (
    notify_processing_success,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.NOTSET)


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
    #'email': ['ChiefDan@gmail.com', 'info@ccrabsc.org'],
    "email": ["ChiefDan@gmail.com"],
    "email_on_failure": True,
    "email_on_retry": False,
    "start_date": pendulum.datetime(2026, 1, 1, tz="UTC"),
}


@dag(
    dag_id="web_resources_backup",
    schedule="0 22 * * *",
    max_active_runs=1,
    catchup=False,
    tags=["backup", "ccrab"],
    default_args=default_args,
)
def web_resources_backup():
    @task()
    def resources_backup(**context) -> str:
        """
        This function performs a backup of web resources by zipping the contents of a specified directory and adding it to an archive.
        """
        logger.info("Beginning the resources_backup task")
        zipped_file = Path()
        try:
            directory_to_archive = Path(Variable.get("MEDIA_DIRECTORY"))
            directory_to_backup_to = Path(
                Variable.get("ARCHIVE_DIRECTORY", default="./")
            ) / Path("web_resources_backups")
            # Make sure the directory exists.
            directory_to_backup_to.mkdir(parents=True, exist_ok=True)
            archive_time = datetime.now()
            file_name = Path(
                f"{archive_time.strftime('%Y%m%d_%H%M%S')}_web_resources.zip"
            )
            zipped_file = directory_to_backup_to / file_name
            zip_directory_relative(directory_to_archive, zipped_file, False)
            #notify_processing_success(
            #    "resources_backup", ["Web Resources Backup", str(zipped_file)]
            #)
            logger.info(f"Finished archiving files in {directory_to_archive}")
        except Exception as e:
            raise e
        logger.info("Finished the resources_backup task")
        return str(zipped_file)

    @task()
    def cleanup_old_backups():

        logger.info("Starting cleanup_old_backups.")

        backup_dir = Path(
            Variable.get("ARCHIVE_DIRECTORY", default="./")
        ) / Path("web_resources_backups")

        backup_files = backup_dir.glob("*.zip")
        deleted_count = 0
        for backup_file in backup_files:
            logger.info(f"Checking age of file: {backup_file}")
            if backup_file.is_file():
                backup_age = backup_file.stat().st_mtime
                time_delta = datetime.now() - timedelta(days=30)
                if backup_age < time_delta.timestamp():
                    backup_file.unlink()
                    logger.info(f"Deleted old backup file: {backup_file}")
                    deleted_count += 1

        logger.info(f"Finished cleanup_old_backups, deleted: {deleted_count} files.")

    @task(trigger_rule="all_success")
    def notify_backup_success(web_resources_backup_file: str):
        notify_processing_success(
            "web resources backup",
            [
                f"CCRAB web resources backup: {web_resources_backup_file}",
                "Old backup cleanup completed successfully.",
            ],
        )

    resources_backup_retval = resources_backup()
    cleanup_task = cleanup_old_backups()
    notification = notify_backup_success(resources_backup_retval)

    resources_backup_retval >> cleanup_task
    cleanup_task >> notification

web_resources_backup()
