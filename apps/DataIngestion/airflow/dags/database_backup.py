import os
import logging
import pendulum
from airflow.sdk import dag, task, Variable
import subprocess
from pathlib import Path
from datetime import datetime, timedelta
from packages.data_utilities import notify_processing_success, notify_processing_failures

logger = logging.getLogger(__name__)
logger.setLevel(logging.NOTSET)

#remote_debug = os.getenv("AIRFLOW_REMOTE_DEBUG", "False")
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
    'owner': 'airflow',
    'email': ['ChiefDan@gmail.com'],
    'email_on_failure': True,
    'email_on_retry': False,
    'start_date': pendulum.datetime(2026, 1, 1, tz="UTC")
}

@dag(
    dag_id="database_backup",
    schedule="0 0 * * *",
    max_active_runs=1,
    catchup=False,
    tags=["ccrab", "backup"],
    default_args=default_args,
)
def database_backup():
    '''
    @task(
        retries=2,
        retry_delay=timedelta(minutes=5),
        trigger_rule="all_done",
    )
    def backup_schema(schema_name: str):
        from airflow.sdk import get_current_context

        logger.info("Starting platforms_backup database backup.")

        database_name = os.environ.get("DATABASE_NAME", default=None)
        database_user = os.environ.get("DATABASE_USER", default=None)
        database_password = os.environ.get("DATABASE_PASSWORD", default=None)
        database_host = os.environ.get("DATABASE_HOST", default=None)
        database_port = os.environ.get("DATABASE_PORT", default=None)

        context = get_current_context()
        timestamp = context["logical_date"].strftime("%Y%m%dT%H%M%S")

        backup_dir = Path(Variable.get("DATABASE_BACKUP_DIRECTORY"))
        backup_dir.mkdir(parents=True, exist_ok=True)

        output_file = backup_dir / f"{schema_name}_database_{timestamp}.dump"
        temporary_file = output_file.with_suffix(".dump.partial")
        logger.info(f"Temporary backup file: {temporary_file}")

        try:
            env = os.environ.copy()
            env["PGPASSWORD"] = database_password

            args =  [
                "pg_dump",
                f"--host={database_host}",
                f"--port={database_port}",
                f"--username={database_user}",
                "--no-password",
                f"--dbname={database_name}",
                f"--schema={schema_name}",
                "--format=custom",
                "--compress=9",
                f"--file={temporary_file}"
             ]
            result = subprocess.run(
                args,
                env=env,
                check=True,
                timeout=3600,  # Stop waiting and terminate after one hour.
            )
        except subprocess.CalledProcessError as exc:
            logger.exception("pg_dump failed with exit code %s", exc.returncode)
            raise
        except subprocess.TimeoutExpired:
            logger.exception("pg_dump exceeded the one-hour timeout")
            raise
        except FileNotFoundError:
            logger.exception("pg_dump executable was not found")
            raise
        else:
            logger.info("pg_dump completed successfully: %s", output_file)

            logger.info(f"pg_dump exited with results {result}")

            logger.info(f"Renaming temp file to : {output_file}")

            temporary_file.replace(output_file)
            return str(output_file)
    '''
    @task(
        retries=2,
        retry_delay=timedelta(minutes=5),
        trigger_rule="all_done",
    )
    def ccrabdb_backup():
        from airflow.sdk import get_current_context

        logger.info("Starting ccrabdb_backup database backup.")


        database_name = os.environ.get("DATABASE_NAME", default=None)
        database_user = os.environ.get("DATABASE_USER", default=None)
        database_password = os.environ.get("DATABASE_PASSWORD", default=None)
        database_host = os.environ.get("DATABASE_HOST", default=None)
        database_port = os.environ.get("DATABASE_PORT", default=None)

        context = get_current_context()
        timestamp = context["logical_date"].strftime("%Y%m%dT%H%M%S")

        backup_dir = Path(Variable.get("DATABASE_BACKUP_DIRECTORY"))
        backup_dir.mkdir(parents=True, exist_ok=True)

        output_file = backup_dir / f"ccrabdb_database_{timestamp}.dump"
        temporary_file = output_file.with_suffix(".dump.partial")
        logger.info(f"Temporary backup file: {temporary_file}")

        try:
            env = os.environ.copy()
            env["PGPASSWORD"] = database_password

            args =  [
                "/usr/lib/postgresql/16/bin/pg_dump",
                f"--host={database_host}",
                f"--port={database_port}",
                f"--username={database_user}",
                "--no-password",
                f"--dbname={database_name}",
                "--format=custom",
                "--compress=9",
                f"--file={temporary_file}"
             ]
            result = subprocess.run(
                args,
                env=env,
                check=True,
                timeout=3600,  # Stop waiting and terminate after one hour.
            )
        except subprocess.CalledProcessError as exc:
            logger.exception("pg_dump failed with exit code %s", exc.returncode)
            raise
        except subprocess.TimeoutExpired:
            logger.exception("pg_dump exceeded the one-hour timeout")
            raise
        except FileNotFoundError:
            logger.exception("pg_dump executable was not found")
            raise
        else:
            logger.info("pg_dump completed successfully: %s", output_file)

            logger.info(f"pg_dump exited with results {result}")

            logger.info(f"Renaming temp file to : {output_file}")

            temporary_file.replace(output_file)
            return str(output_file)

    @task(
        retries=2,
        retry_delay=timedelta(minutes=5),
        trigger_rule="all_done",
    )

    def airflow_backup():
        from airflow.sdk import get_current_context

        logger.info("Starting airflow_backup database backup.")


        database_name = os.environ.get("AIRFLOW_DB_NAME", default=None)
        database_user = os.environ.get("AIRFLOW_DB_USER", default=None)
        database_password = os.environ.get("AIRFLOW_DB_PASSWORD", default=None)
        database_host = os.environ.get("AIRFLOW_DB_HOST", default=None)
        database_port = os.environ.get("AIRFLOW_DB_PORT", default=None)

        context = get_current_context()
        timestamp = context["logical_date"].strftime("%Y%m%dT%H%M%S")

        backup_dir = Path(Variable.get("DATABASE_BACKUP_DIRECTORY"))
        backup_dir.mkdir(parents=True, exist_ok=True)

        output_file = backup_dir / f"airflow_database_{timestamp}.dump"
        temporary_file = output_file.with_suffix(".dump.partial")
        logger.info(f"Temporary backup file: {temporary_file}")

        try:
            env = os.environ.copy()
            env["PGPASSWORD"] = database_password

            args =  [
                "/usr/lib/postgresql/16/bin/pg_dump",
                f"--host={database_host}",
                f"--port={database_port}",
                f"--username={database_user}",
                "--no-password",
                f"--dbname={database_name}",
                "--format=custom",
                "--compress=9",
                f"--file={temporary_file}"
             ]
            result = subprocess.run(
                args,
                env=env,
                check=True,
                timeout=3600,  # Stop waiting and terminate after one hour.
            )
        except subprocess.CalledProcessError as exc:
            logger.exception("pg_dump failed with exit code %s", exc.returncode)
            raise
        except subprocess.TimeoutExpired:
            logger.exception("pg_dump exceeded the one-hour timeout")
            raise
        except FileNotFoundError:
            logger.exception("pg_dump executable was not found")
            raise
        else:
            logger.info("pg_dump completed successfully: %s", output_file)

            logger.info(f"pg_dump exited with results {result}")

            logger.info(f"Renaming temp file to : {output_file}")

            temporary_file.replace(output_file)
            return str(output_file)


    @task()
    def cleanup_old_backups():

        logger.info("Starting cleanup_old_backups.")

        backup_dir = Path(Variable.get("DATABASE_BACKUP_DIRECTORY"))
        backup_files = backup_dir.glob("*.dump")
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
    def notify_backup_success(ccrabdb_file: str, airflow_file: str):
        notify_processing_success(
            "database backup",
            [
                f"CCRAB database backup: {ccrabdb_file}",
                f"Airflow database backup: {airflow_file}",
                "Old backup cleanup completed successfully.",
            ],
        )

    '''
    schemas = ["django", "platforms", "projects"]

    previous_task = None

    for schema_name in schemas:
        current_task = backup_schema.override(
            task_id=f"backup_{schema_name}",
        )(schema_name=schema_name)

        if previous_task is not None:
            previous_task >> current_task

        previous_task = current_task
    '''
    ccrabdb = ccrabdb_backup()
    airflow = airflow_backup()
    cleanup = cleanup_old_backups()

    notification = notify_backup_success(ccrabdb, airflow)

    ccrabdb >> airflow >> cleanup
    cleanup >> notification
database_backup()