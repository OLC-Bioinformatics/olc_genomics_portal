"""
Collection of tasks for the COWBAT app
"""

# Standard library imports
import csv
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from decimal import Decimal
from glob import glob
from io import StringIO

import ete3
import pandas as pd

# Third-party library imports
from Bio import SeqIO
from celery import shared_task

# Django-related imports
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone as django_timezone
from django.utils.translation import gettext as _
from sentry_sdk import capture_exception
from strainchoosr import strainchoosr

# Local imports
from olc_webportalv2.ampliseq.tasks import check_ampliseq_tasks
from olc_webportalv2.common.batch_client import (
    BatchServiceClient,
    BatchServiceError,
)
from olc_webportalv2.common.batch_recovery import retry_failed_pool_resize
from olc_webportalv2.common.email_i18n import recipient_language
from olc_webportalv2.common.benchmarks import normalise_benchmark_name
from olc_webportalv2.common.methods import (
    create_batch_client,
    generic_api_submit,
    send_email,
)
from olc_webportalv2.common.media_retention import clean_local_media
from olc_webportalv2.common.research_storage import get_research_storage
from olc_webportalv2.common.storage_client import (
    StorageServiceError,
    get_storage_client,
)
from olc_webportalv2.cowbat.models import (
    AzureTask,
    NanoporeFile,
    NanoporeManifest,
    NanoporeProcessingBatch,
    SequencingRun,
    SummaryMetadata,
)
from olc_webportalv2.cowsnphr.tasks import (
    check_cowsnphr_tasks,
)
from olc_webportalv2.geneseekr.models import (
    AMRAzureRequest,
    AMRDetail,
    AMRSummary,
    GeneSeekrAzureRequest,
    GeneSeekrDetail,
    GeneSeekrRequest,
    ProkkaAzureRequest,
    ProkkaRequest,
    TopBlastHit,
    Tree,
    TreeAzureRequest,
)
from olc_webportalv2.primer_finder.tasks import (
    check_validator_tasks,
    check_verifier_tasks,
)
from olc_webportalv2.vir_typer.models import (
    VirTyperAzureRequest,
    VirTyperProject,
)

logger = logging.getLogger(__name__)


def create_container(container_name, blob_service_client=None):
    (blob_service_client or get_storage_client()).ensure_container(
        container_name
    )


def upload_blob_from_path(
    container_name, blob_name, file_path, blob_service_client=None
):
    client = blob_service_client or get_storage_client()
    client.ensure_container(container_name)
    return client.upload_file(container_name, blob_name, file_path)


def download_blob_to_path(
    container_name, blob_name, file_path, blob_service_client=None
):
    client = blob_service_client or get_storage_client()
    return client.download_file(container_name, blob_name, file_path)


def download_container(blob_service_client, container_name, output_dir):
    directory_prefixes = set()
    for item in blob_service_client.iter_objects(container_name):
        parts = item.name.rstrip('/').split('/')
        directory_prefixes.update(
            '/'.join(parts[:index]) for index in range(1, len(parts))
        )
    for item in blob_service_client.iter_objects(container_name):
        if (
            item.name.endswith('/')
            or item.name.rstrip('/') in directory_prefixes
        ):
            continue
        blob_service_client.download_file(
            container_name,
            item.name,
            os.path.join(output_dir, container_name, item.name),
        )


def generate_download_link(
    blob_service_client,
    container_name,
    blob_name=None,
    output_zipfile=None,
    expiry=7,
):
    if output_zipfile:
        blob_name = os.path.basename(output_zipfile)
        blob_service_client.ensure_container(container_name)
        blob_service_client.upload_file(
            container_name, blob_name, output_zipfile
        )
    return blob_service_client.create_transfer_url(
        container_name,
        "read",
        name=blob_name,
        expires_in_seconds=expiry * 24 * 60 * 60,
    )


@shared_task
def rename_research_container_task(sequencing_run_pk, old_name, new_name):
    """Move a research run's blobs and update its database record."""
    sequencing_run = SequencingRun.objects.get(pk=sequencing_run_pk)
    sequencing_run.rename_status = "running"
    sequencing_run.rename_target = new_name
    sequencing_run.save(update_fields=["rename_status", "rename_target"])

    try:
        get_research_storage().rename_container(old_name, new_name)
    except Exception as exc:
        sequencing_run.rename_status = "failed"
        sequencing_run.errors = (sequencing_run.errors or []) + [
            f"Rename failed: {str(exc)[:220]}"
        ]
        sequencing_run.save(
            update_fields=["rename_status", "rename_target", "errors"]
        )
        raise

    sequencing_run.run_name = new_name
    sequencing_run.container = new_name
    sequencing_run.rename_status = "complete"
    sequencing_run.rename_target = new_name
    sequencing_run.save(
        update_fields=[
            "run_name",
            "container",
            "rename_status",
            "rename_target",
        ]
    )
    return new_name


@shared_task
def run_cowbat_batch(
    sequencing_run_pk: int,
):
    """
    Run the cowbat batch task.

    Parameters:
    sequencing_run_pk (int): Primary key of the sequencing run.

    Returns:
    None
    """
    # Get the sequencing run object
    sequencing_run = SequencingRun.objects.get(pk=sequencing_run_pk)
    run_folder = os.path.join("olc_webportalv2", "media", str(sequencing_run))

    # Set the name of the container
    sequencing_run.container = str(sequencing_run).lower().replace("_", "-")
    if sequencing_run.task_started_at is None:
        sequencing_run.task_started_at = datetime.now(timezone.utc)
    sequencing_run.task_queue = "cowbat"
    sequencing_run.workflow_state = "uploading"
    sequencing_run.save(
        update_fields=[
            "container",
            "task_started_at",
            "task_queue",
            "workflow_state",
        ]
    )

    try:
        blob_service = get_storage_client()

        # Check if all files are present. If not, change status to
        # 'UploadError'
        if not os.path.isdir(run_folder):
            os.makedirs(run_folder)
        container_name = sequencing_run.run_name.lower().replace("_", "-")
        blob_filenames = []
        read_counts = {
            seqid: [0, 0] for seqid in sequencing_run.seqids
        }
        for blob in blob_service.iter_objects(container_name):
            if sequencing_run.nextseq:
                blob_filenames.append(blob.name)
            for seqid, counts in read_counts.items():
                if fnmatch.fnmatch(blob.name, seqid + "*_R1*"):
                    counts[0] += 1
                if fnmatch.fnmatch(blob.name, seqid + "*_R2*"):
                    counts[1] += 1
        all_files_present = all(
            forward_count == 1 and reverse_count == 1
            for forward_count, reverse_count in read_counts.values()
        )

        if all_files_present is False:
            sequencing_run.status = "UploadError"
            sequencing_run.workflow_state = "error"
            sequencing_run.failure_stage = "upload"
            sequencing_run.task_finished_at = datetime.now(timezone.utc)
            sequencing_run.save(
                update_fields=[
                    "status",
                    "workflow_state",
                    "failure_stage",
                    "task_finished_at",
                ]
            )
            return

        # Process NextSeq runs differently
        if sequencing_run.nextseq:
            print("Processing NextSeq")
            nextseq_run(
                blob_service_client=blob_service,
                blob_files=blob_filenames,
                container_name=container_name,
                sequencing_run=sequencing_run,
            )
            return

        # Submit the batch API request
        submit_batch(run_folder=run_folder, sequencing_run=sequencing_run)
    except Exception as exc:
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        fh = logging.FileHandler(os.path.join(run_folder, "error"))
        fh.setLevel(logging.INFO)
        logger.addHandler(fh)
        logger.exception(exc)
        capture_exception(exc)
        sequencing_run.status = "Error"
        sequencing_run.workflow_state = "error"
        sequencing_run.failure_stage = "submission"
        sequencing_run.task_finished_at = datetime.now(timezone.utc)
        sequencing_run.errors.append(f"Cowbat submission failed: {exc}")
        sequencing_run.save(
            update_fields=[
                "status",
                "workflow_state",
                "failure_stage",
                "task_finished_at",
                "errors",
            ]
        )


def submit_batch(
    run_folder: str,
    sequencing_run: SequencingRun,
    vm_size: str = "Standard_D32s_v3",
) -> None:
    """
    Submits a batch job to Azure Batch service and creates an AzureTask object
    to track the job.

    This function creates an Azure Batch job with the specified settings and
    then creates a new AzureTask object to track the job. The Azure Batch job
    runs on a virtual machine of the specified size, and the input container
    is kept after the job is done. The exit code of the job is stored in a
    file in the run folder.

    Parameters:
    run_folder (str): The path of the folder where the run files are located.
    sequencing_run (SequencingRun): The sequencing run object associated with
    the job.
    vm_size (str, optional): The size of the virtual machine to use for the
    job. Defaults to 'Standard_D32s_v3'.

    Returns:
    None
    """

    # Create a variable to store the extremely long path information
    path = f"$AZ_BATCH_NODE_MOUNTS_DIR/{sequencing_run.container}"

    # Define the system call
    command = (
        "source $CONDA/activate /envs/cowbat && "
        f"mkdir -p /datadrive/{sequencing_run.container} && "
        f"cp -R {path} /datadrive/ && "
        "assembly_pipeline.py "
        f"-s /datadrive/{sequencing_run.container} "
        "-r /databases/0.5.0.23"
    )

    # Add basic assembly and preprocess arguments as required
    if sequencing_run.basic_assembly:
        command += " -b"
    if sequencing_run.preprocess:
        command += " -p"

    # Update the command with the final steps to copy the files back from the
    # datadrive to the container
    command += (
        f"; pipeline_status=$?; "
        f"rsync -a /datadrive/{sequencing_run.container}/ "
        f"$AZ_BATCH_NODE_MOUNTS_DIR/{sequencing_run.container}/; "
        f"rsync_status=$?; "
        f"sync; "
        f"rm -rf /datadrive/{sequencing_run.container}; "
        f"if [ $pipeline_status -ne 0 ]; then exit $pipeline_status; fi; "
        f"if [ $rsync_status -ne 0 ]; then exit $rsync_status; fi; "
        f"exit 0"
    )

    # Submit the API call
    cowbat_api_submit(
        command=command,
        run_folder=run_folder,
        sequencing_run=sequencing_run,
        vm_size=vm_size,
    )


def cowbat_api_submit(
    command: str,
    run_folder: str,
    sequencing_run: SequencingRun,
    vm_size: str,
) -> None:
    """
    Submits a job to the Batch API.

    This function sends a POST request to the Batch API with the specified
    command, container name, and VM size.  It then updates the provided
    SequencingRun object with the response data from the API and saves
    the changes. Finally, it creates a new AzureTask object associated with
    the SequencingRun.

    Args:
        command (str): The command to be run.
        run_folder (str): The folder where the run files are located.
        sequencing_run (SequencingRun): The SequencingRun object to be updated.
        vm_size (str): The size of the VM where the command will be run.

    Returns:
        None
    """

    # Submit the API call and get the JSON data from the response
    response_data = generic_api_submit(
        command=command,
        container_name=sequencing_run.container,
        vm_size=vm_size,
        input_file_pattern=None,
        analysis_type="COWBAT",
        unique_id="FoodPort",
    )

    # Print the data
    print("Batch API response", response_data)

    # Update the model with the response data
    sequencing_run.pool_id = response_data.get("pool_id", "")
    sequencing_run.job_id = response_data.get("job_id", "")

    # This is only taking the first entry from the tasks, as there should
    # only be one
    tasks = response_data.get("tasks", [])
    sequencing_run.task_id = tasks[0] if tasks else ""
    sequencing_run.batch_submit_status = response_data.get("status", "")
    sequencing_run.batch_submit_errors = response_data.get("error", "")
    sequencing_run.status = "Processing"
    sequencing_run.workflow_state = "submitted"
    sequencing_run.failure_stage = ""
    sequencing_run.task_queue = "cowbat"
    sequencing_run.task_submitted_at = datetime.now(timezone.utc)

    # Save the changes
    sequencing_run.save()

    # Create a new AzureTask object
    AzureTask.objects.create(
        sequencing_run=sequencing_run,
        exit_code_file=os.path.join(run_folder, "exit_codes.txt"),
    )


def nextseq_run(
    blob_service_client,
    blob_files: list,
    container_name: str,
    sequencing_run: SequencingRun,
) -> None:
    """
    Split NextSeq runs into manageable sizes, copy blobs to appropriate
    containers and run the assembly pipeline on each sub-sequencing run
    :param blob_service_client: Provider-neutral Storage client
    :param blob_files: List of blob files
    :param sequencing_run: SequencingRun object
    """
    container_name = (
        container_name
        or sequencing_run.container
        or str(sequencing_run).lower().replace("_", "-")
    )

    # Check if a sample sheet is present
    if "SampleSheet.csv" in blob_files:
        print("Sample sheet present")
        sub_runs = sample_sheet(
            blob_service_client=blob_service_client,
            container_name=container_name,
            run_name=sequencing_run.run_name,
            file_names=blob_files,
        )
    else:
        # Create the sub_runs dictionary without a sample sheet
        sub_runs = no_sample_sheet(
            blob_service_client=blob_service_client,
            blob_files=blob_files,
            container_name=container_name,
        )

    # Store the base container name for use in creating sub-container names
    base_container_name = container_name

    # Submit the each sub-sequencing job to Azure Batch
    for i in sub_runs:
        run_name = sequencing_run.run_name
        sub_container_name = f"{base_container_name}-{i}"
        print(f"Processing run {run_name} in container {sub_container_name}")

        # Set the path to store the configuration file
        local_path = os.path.join(
            os.path.join(
                "olc_webportalv2", "media", run_name, f"sub_sample_sheets-{i}"
            )
        )

        # Create a SequenceRun object for each sub-sequencing run
        submitted_at = sequencing_run.task_submitted_at or datetime.now(
            timezone.utc
        )
        sub_sequencing_run, _ = SequencingRun.objects.get_or_create(
            run_name=sub_container_name,
            defaults={
                "container": sub_container_name,
                "seqids": sub_runs[i],
                "basic_assembly": sequencing_run.basic_assembly,
                "preprocess": sequencing_run.preprocess,
                "nextseq": True,
                "progress": "Processing",
                "status": "Processing",
                "user": sequencing_run.user,
                "emails_array": sequencing_run.emails_array,
                "workflow_state": "submitted",
                "task_submitted_at": submitted_at,
                "task_started_at": datetime.now(timezone.utc),
                "task_queue": "cowbat",
            },
        )
        os.makedirs(local_path, exist_ok=True)
        try:
            #  Recreate the archive name
            # Redefine the batch nodes path
            path = f"$AZ_BATCH_NODE_MOUNTS_DIR/{sub_container_name}"

            # Define the system call
            command = (
                f"source $CONDA/activate /envs/cowbat && "
                f"mkdir -p /datadrive/{sub_container_name} && "
                f"cp -R {path} /datadrive/ && "
                f"assembly_pipeline.py "
                f"-s /datadrive/{sub_container_name} "
                f"-r /databases/0.5.0.23 "
                f"; pipeline_status=$?; "
                f"rsync -a /datadrive/{sub_container_name}/ "
                f"$AZ_BATCH_NODE_MOUNTS_DIR/{sub_container_name}/; "
                f"rsync_status=$?; "
                f"sync; "
                f"rm -rf /datadrive/{sub_container_name}; "
                f"if [ $pipeline_status -ne 0 ]; then exit $pipeline_status; fi; "
                f"if [ $rsync_status -ne 0 ]; then exit $rsync_status; fi; "
                f"exit 0"
            )

            # Submit the API batch request
            cowbat_api_submit(
                command=command,
                run_folder=local_path,
                sequencing_run=sub_sequencing_run,
                vm_size="Standard_D48s_v3",
            )
        except Exception as exc:
            logger = logging.getLogger()
            logger.setLevel(logging.INFO)
            fh = logging.FileHandler(os.path.join(local_path, "error"))
            fh.setLevel(logging.INFO)
            logger.addHandler(fh)
            logger.exception(exc)
            capture_exception(exc)
            SequencingRun.objects.filter(pk=sub_sequencing_run.pk).update(
                status="Error",
                workflow_state="error",
                failure_stage="submission",
                task_finished_at=datetime.now(timezone.utc),
            )


def sample_sheet(
    blob_service_client,
    container_name: str,
    run_name: str,
    file_names: list,
    max_samples: int = 40,
) -> dict:
    """
    Download the SampleSheet.csv from the blob container and parse it to
    determine the number of samples and the number of sub-runs required
    :param blob_service_client: Provider-neutral Storage client
    :param container_name: Name of the blob container
    :param run_name: Name of the sequencing run
    :param file_names: List of file names in the blob container
    :param max_samples (int): Maximum number of samples allowed in a sub-run.
    Default is 40
    :return: Dictionary containing the samples for each sub-run
    """
    # Download the SampleSheet.csv from the blob container
    download_blob_to_path(
        container_name=container_name,
        blob_name="SampleSheet.csv",
        file_path=os.path.join(
            "olc_webportalv2", "media", run_name, "SampleSheet.csv"
        ),
        blob_service_client=blob_service_client,
    )
    # Parse the SampleSheet.csv to determine the number of samples and the
    # number of sub-runs required
    sample_sheet_path = os.path.join(
        "olc_webportalv2", "media", run_name, "SampleSheet.csv"
    )

    # Rename the NextSeq SampleSheet.csv file
    new_file_name = "NextSeqSampleSheet.csv"
    new_path = os.path.join(os.path.dirname(sample_sheet_path), new_file_name)

    # Check to see if the sample sheet is a NextSeq-style
    nextseq = check_sample_sheet_format(file_path=sample_sheet_path)

    # Reformat the sample sheet
    if nextseq:
        # Rename the file
        os.rename(sample_sheet_path, new_path)

        # Convert a NextSeq-style sample sheet to one that is more
        # easily parseable
        convert_sample_sheet(
            nextseq_sample_sheet=new_path, output_file_path=sample_sheet_path
        )

    # Initialize an empty list to store the header lines
    header = []

    # Initialize an empty list to store the sample names
    sample_names = []
    # Open the sample sheet file in read mode with utf-8 encoding
    with open(sample_sheet_path, "r", encoding="utf-8") as samplesheet:
        # Create a CSV reader object
        reader = csv.reader(samplesheet)

        # Convert the reader object to a list of lines
        lines = list(reader)

        # Initialize a flag to indicate whether we're in the body of the file
        body = False

        # Iterate over each line in the file
        for line in lines:
            # If we're not in the body of the file
            if not body:
                # Append the line to the header
                header.append(line)

                # Iterate over each sub-line in the line
                for sub_line in line:
                    # If the subline contains 'Sample_ID'
                    if "Sample_ID" in sub_line:
                        # Set the flag to indicate that we're in the body of
                        # the file
                        body = True

            # If we're in the body of the file
            else:
                # Append the line to the sample names
                sample_names.append(line)

    # Count the number of samples
    num_samples = len(sample_names)

    # Perform floor division to determine the number of sub-runs required
    # e.g. 192 samples / 40 samples = 4 sub-runs
    num_sub_runs = num_samples // max_samples

    # Calculate the remainder of the division to determine if there are any
    # samples left over that will be added to an additional sub-run
    # e.g. 192 samples % 40 samples = 32 samples, which does not equal zero,
    # so add an additional sub-run
    if num_samples % max_samples != 0:
        num_sub_runs += 1

    # Create a dictionary to hold the samples for each sub-run
    sub_runs = {i + 1: [] for i in range(num_sub_runs)}

    # Create a copy of the sub_runs dictionary
    sub_runs_copy = {i + 1: [] for i in range(num_sub_runs)}

    # Distribute the samples across the sub-runs
    for i, sample in enumerate(sorted(sample_names)):
        # Calculate the sub-run index
        sub_run_index = i // max_samples

        # Add the sample to the appropriate sub-run
        sub_runs[sub_run_index + 1].append(sample[0])

        # Add the full line to the appropriate sub-run
        sub_runs_copy[sub_run_index + 1].append(sample)

    # Create and upload the sub-sample sheets to the blob container
    create_sub_sample_sheet(
        blob_service_client=blob_service_client,
        sub_runs=sub_runs_copy,
        container_name=container_name,
        header=header,
        file_path=os.path.join("olc_webportalv2", "media", run_name),
        file_names=file_names,
    )
    return sub_runs


def create_sub_sample_sheet(
    blob_service_client,
    container_name: str,
    file_names: list,
    file_path: str,
    header: list,
    sub_runs: dict,
):
    """
    Create a sub-sample sheet for each sub-run
    :param blob_service_client: Provider-neutral Storage client
    :param container_name: Name of the blob container
    :param file_names: List of file names in the blob container
    :param file_path: Path to the sub-sample sheets
    :param header: Header of the SampleSheet.csv
    :param sub_runs: Dictionary containing the samples for each sub-run
    """
    # Set the path to the sub-sample sheets
    sample_sheet_path = os.path.join(file_path, "sub_sample_sheets")
    # Iterate over the sub-runs and create the sub-sample sheets
    for i, sub_run in sub_runs.items():
        # Set the path to the sub-sample sheet
        sub_sample_sheet = header + sub_run
        sub_sample_sheet_path = sample_sheet_path + f"-{i}"

        # Create the sub-sample sheet path if required
        os.makedirs(sub_sample_sheet_path, exist_ok=True)
        with open(
            os.path.join(sub_sample_sheet_path, "SampleSheet.csv"),
            "w",
            newline="",
            encoding="utf-8",
        ) as subsamplesheet:
            writer = csv.writer(subsamplesheet)
            writer.writerows(sub_sample_sheet)

        # Create the sub-container
        sub_container_name = create_sub_container(
            blob_service_client=blob_service_client,
            container_name=container_name,
            i=i,
        )

        # Iterate over the samples in the sub-run and copy the FASTQ files to
        # the sub-container
        for sample in sorted(sub_run):
            # Extract the sample name from the sample line
            sample_name = sample[0]

            # Copy the FASTQ files for the sample to the sub-container
            copy_blobs(
                blob_service_client=blob_service_client,
                container_name=container_name,
                sample_name=sample_name,
                file_names=file_names,
                sub_container_name=sub_container_name,
            )

        # Upload the sample sheet to the sub-container
        upload_blob_from_path(
            container_name=sub_container_name,
            blob_name="SampleSheet.csv",
            file_path=os.path.join(sub_sample_sheet_path, "SampleSheet.csv"),
            blob_service_client=blob_service_client,
        )


def create_sub_container(blob_service_client, container_name: str, i: int):
    """
    Create a sub-container for the sub-run
    :param blob_service_client: Provider-neutral Storage client
    :param container_name: Name of the blob container
    :param i: Index of the sub-run
    :return: Name of the sub-container
    """
    sub_container_name = container_name + f"-{i}"
    create_container(
        sub_container_name, blob_service_client=blob_service_client
    )
    return sub_container_name


def copy_blobs(
    blob_service_client,
    container_name: str,
    file_names: list,
    sample_name: str,
    sub_container_name: str,
):
    """
    Copy blobs from a container to a sub-container
    :param blob_service_client: Provider-neutral Storage client
    :param container_name: Name of the blob container
    :param file_names: List of file names in the blob container
    :param sample_name: Name of the sample
    :param sub_container_name: Name of the sub-container
    """
    fastq_files = [fastq for fastq in file_names if sample_name in fastq]

    for fastq in fastq_files:
        blob_service_client.copy_object(
            container_name,
            fastq,
            sub_container_name,
            fastq,
        )


def no_sample_sheet(
    blob_service_client,
    blob_files: list,
    container_name: str,
    max_samples: int = 40,
) -> dict:
    """
    Count the number of samples in a blob container and distribute the
    samples across sub-runs
    :param blob_service_client: Provider-neutral Storage client
    :param blob_files: List of file names in the blob container
    :param container_name: Name of the blob container
    :param max_samples: Maximum number of samples per sub-run
    :return: Dictionary containing the samples for each sub-run
    """
    sample_names = {
        fastq.split("_")[0] for fastq in blob_files if fastq.endswith(".gz")
    }

    num_samples = len(sample_names)
    if max_samples <= 0:
        raise ValueError("max_samples must be greater than zero")
    num_sub_runs = (num_samples + max_samples - 1) // max_samples

    sub_runs = {i + 1: [] for i in range(num_sub_runs)}

    samples_per_sub_run, remainder = (
        divmod(num_samples, num_sub_runs) if num_sub_runs else (0, 0)
    )
    samples = sorted(sample_names)
    sample_index = 0
    for sub_run_index in range(num_sub_runs):
        group_size = samples_per_sub_run + (
            1 if sub_run_index < remainder else 0
        )
        sub_runs[sub_run_index + 1] = samples[sample_index : sample_index + group_size]
        sample_index += group_size

    for i, sub_run in sub_runs.items():
        sub_container_name = create_sub_container(
            blob_service_client=blob_service_client,
            container_name=container_name,
            i=i,
        )

        for sample_name in sorted(sub_run):
            copy_blobs(
                blob_service_client=blob_service_client,
                container_name=container_name,
                sample_name=sample_name,
                file_names=blob_files,
                sub_container_name=sub_container_name,
            )

    return sub_runs


def load_report(report, seq_run):
    """
    Load the summary report into the SequencingRun model
    :param report: Path to the summary report
    :param seq_run: SequencingRun object
    :return: None if the report does not exist
    """
    if not os.path.isfile(report):
        seq_run.status = "Error"
        seq_run.workflow_state = "error"
        seq_run.failure_stage = "cleanup"
        seq_run.task_finished_at = datetime.now(timezone.utc)
        seq_run.errors.append("Summary report not found in blob storage.")
        seq_run.save(
            update_fields=[
                "status",
                "workflow_state",
                "failure_stage",
                "task_finished_at",
                "errors",
            ]
        )
        return None
    report_columns = [
        "SeqID",
        "SampleName",
        "Genus",
        "E_coli_Serotype",
        "SISTR_serovar",
        "GeneSeekr_Profile",
        "Vtyper_Profile",
        "rMLST_Result",
        "MLST_Result",
        "N50",
        "NumContigs",
        "TotalLength",
        "AverageCoverageDepth",
        "ConfindrContamSNVs",
        "SequencingDate",
        "Analyst",
        "Flowcell",
        "MachineName",
        "AssemblyDate",
        "PipelineVersion",
        "Database",
    ]
    normalized_report = StringIO()
    with open(report, newline="", encoding="utf-8-sig") as report_file:
        writer = csv.writer(normalized_report)
        for row in csv.reader(report_file):
            if len(row) > len(report_columns):
                extra_fields = row[len(report_columns) :]
                if any(field.strip() for field in extra_fields):
                    raise ValueError(
                        "Summary report row has more fields than expected."
                    )
                row = row[: len(report_columns)]
            writer.writerow(row)

    normalized_report.seek(0)
    report_data = pd.read_csv(
        normalized_report,
        names=report_columns,
        header=None,
        sep=",",
    )
    if report_data.iloc[0].tolist() == report_columns:
        report_data = report_data.iloc[1:]
    summary_dict = report_data.fillna("ND").transpose().to_dict()
    SummaryMetadata.objects.update_or_create(
        sequencing_run=seq_run, summary_results=summary_dict
    )

    return True


@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def cowbat_cleanup(sequencing_run_pk: int):
    """
    Perform clean up tasks for a completed sequencing run
    :param sequencing_run_pk: Primary key of the SequencingRun object
    """
    # Get the SequencingRun object
    sequencing_run = SequencingRun.objects.get(pk=sequencing_run_pk)

    # With the sequencing run done, need to put create a zipfile with
    # assemblies and reports for user to download.
    # First create a folder.
    run_folder = os.path.join("olc_webportalv2", "media", str(sequencing_run))
    reports_and_assemblies_folder = os.path.join(
        "olc_webportalv2",
        "media",
        str(sequencing_run),
        "reports_and_assemblies",
    )
    if not os.path.isdir(reports_and_assemblies_folder):
        os.makedirs(reports_and_assemblies_folder)
    container_name = sequencing_run.run_name.lower().replace("_", "-")
    blob_service = get_storage_client()
    # Download all reports and assemblies to reports and assemblies folder.
    assemblies_folder = os.path.join(
        "olc_webportalv2",
        "media",
        str(sequencing_run),
        "reports_and_assemblies",
        "BestAssemblies",
    )

    reports_folder = os.path.join(
        "olc_webportalv2",
        "media",
        str(sequencing_run),
        "reports_and_assemblies",
        "reports",
    )
    if not os.path.isdir(assemblies_folder):
        os.makedirs(assemblies_folder)
    if not os.path.isdir(reports_folder):
        os.makedirs(reports_folder)

    # List all the things in the container - if it's a file in reports folder
    # or an assembly, download it.
    blob_filenames = []
    for blob in blob_service.iter_objects(container_name):
        blob_filenames.append(blob.name)
        if fnmatch.fnmatch(
            blob.name, os.path.join("BestAssemblies", "*.fasta")
        ):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    assemblies_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )
        elif fnmatch.fnmatch(blob.name, os.path.join("reports", "*.csv")):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    reports_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )
        elif fnmatch.fnmatch(blob.name, os.path.join("reports", "*.tsv")):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    reports_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )
        elif fnmatch.fnmatch(blob.name, os.path.join("reports", "*.fa")):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    reports_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )
        elif fnmatch.fnmatch(blob.name, os.path.join("reports", "*.xlsx")):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    reports_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )

        # Also get the SampleSheet put into the reports folder.
        elif fnmatch.fnmatch(blob.name, os.path.join("SampleSheet.csv")):
            download_blob_to_path(
                container_name=container_name,
                blob_name=blob.name,
                file_path=os.path.join(
                    reports_folder, os.path.split(blob.name)[1]
                ),
                blob_service_client=blob_service,
            )

    # Update combinedMetadata.csv with read‑filenames
    add_read_filenames_to_metadata(
        sequencing_run=sequencing_run,
        blob_service_client=blob_service,
        container_name=container_name,
        reports_folder=reports_folder,
        blob_filenames=blob_filenames,
    )

    # Load the necessary reports into the SequencingRun model
    report_complete = load_report(
        report=os.path.join(reports_folder, "summaryMetadata.csv"),
        seq_run=SequencingRun.objects.get(pk=sequencing_run_pk),
    )

    # With that done, create a zipfile.
    blob_name = sequencing_run.container + ".zip"
    shutil.make_archive(
        os.path.join(run_folder, sequencing_run.container),
        "zip",
        reports_and_assemblies_folder,
    )

    # Set the name of the blob container where the zip file will be uploaded
    report_assembly_container = (
        f"cowbat-integration-{sequencing_run.pk}"
        if sequencing_run.integration_test
        else "reports-and-assemblies"
    )

    # Upload the zip file to the blob container
    upload_blob_from_path(
        container_name=report_assembly_container,
        blob_name=blob_name,
        file_path=os.path.join(run_folder, blob_name),
        blob_service_client=blob_service,
    )

    # Generate a SAS URL for the zip file and update the SequencingRun object
    # with the download link
    sas_url = generate_download_link(
        blob_service_client=blob_service,
        container_name=report_assembly_container,
        blob_name=os.path.basename(os.path.join(run_folder, blob_name)),
        expiry=7,
    )

    # Update the SequencingRun object with the download link and remove the
    # local media folder for the run to save space.
    SequencingRun.objects.filter(pk=sequencing_run_pk).update(
        download_link=sas_url
    )
    shutil.rmtree(
        os.path.join("olc_webportalv2", "media", str(sequencing_run))
    )

    # Break if the report could not be loaded
    if not report_complete:
        return

    # Run is now considered complete! Update to let user know and send email
    # to people that need to know.
    try:
        seq_run = SequencingRun.objects.get(pk=sequencing_run_pk)
        if seq_run.status != "Error":
            seq_run.status = "Complete"
            seq_run.workflow_state = "complete"
            seq_run.failure_stage = ""
            seq_run.percent_complete = Decimal("100.00")
            seq_run.task_finished_at = datetime.now(timezone.utc)
            seq_run.save(
                update_fields=[
                    "status",
                    "workflow_state",
                    "failure_stage",
                    "percent_complete",
                    "task_finished_at",
                ]
            )
    except ObjectDoesNotExist:
        pass

    # Finally (but actually this time) send emails to relevant people to let
    # them know that things have worked.
    realtime_strains = []
    for seqid in sequencing_run.realtime_strains:
        if sequencing_run.realtime_strains[seqid] == "True":
            realtime_strains.append(seqid)

    # Create a list of recipients based on the environment. In production,
    # send to default recipients
    if settings.ENVIRONMENT == "PROD" and not sequencing_run.integration_test:
        recipient_list = [
            "catherine.carrillo@inspection.gc.ca",
            "monique.arts@inspection.gc.ca",
            "adam.koziol@inspection.gc.ca",
            "ashley.cooper@inspection.gc.ca",
            "bridgette.kelly@inspection.gc.ca",
        ]

        # Send customized emails to each recipient based on their role
        for recipient in recipient_list:
            with recipient_language(recipient):
                if recipient in {
                    "ashley.cooper@inspection.gc.ca",
                    "bridgette.kelly@inspection.gc.ca",
                }:
                    body = _(
                        "Please download the blob container to local OLC storage. "
                    )
                elif recipient == "monique.arts@inspection.gc.ca":
                    body = _("Please add this data to the OLC database. ")
                else:
                    body = ""

                body += _(
                    "Reports and assemblies are available at the "
                    "following link: %(url)s\n"
                ) % {"url": sas_url}
                if realtime_strains:
                    body += _(
                        "In this run, the following strains will need "
                        "ROGAs created: %(strains)s"
                    ) % {"strains": realtime_strains}

                send_email(
                    subject=_("Run %(run)s has finished assembly.")
                    % {"run": sequencing_run},
                    body=body,
                    recipient=recipient,
                )


def add_read_filenames_to_metadata(
    sequencing_run: SequencingRun,
    blob_service_client,
    container_name: str,
    reports_folder: str,
    blob_filenames: list,
) -> None:
    """
    Add two columns, ``R1_file`` and ``R2_file`` to
    ``combinedMetadata.csv`` and upload the modified file to the run container.

    ``blob_filenames`` should be a simple list of all blob names in the
    container (typically the result of ``[b.name for b in blobs]``).

    The columns are only created once; if they already exist we simply update
    empty cells and leave existing data alone.  Any seqid for which the
    forward/reverse lists are empty is recorded in
    ``sequencing_run.errors``.

    Args:
        sequencing_run: Run whose metadata and errors are updated.
        blob_service_client: Storage client used to upload the CSV.
        container_name: Storage container for the run.
        reports_folder: Local directory containing the metadata CSV.
        blob_filenames: Object paths available in the run container.
    """
    # Set the path to the combinedMetadata.csv file
    csv_name = "combinedMetadata.csv"
    csv_path = os.path.join(reports_folder, csv_name)

    # Check if the combinedMetadata.csv file exists; if not, return early
    if not os.path.isfile(csv_path):
        # nothing to do if the report is not present
        return

    # Read the CSV into a DataFrame
    try:
        df = pd.read_csv(csv_path)
    except Exception as exc:  # pragma: no cover
        sequencing_run.errors.append(f"could not read {csv_name}: {exc}")
        sequencing_run.save()
        return

    # Convert any existing columns to string/object and replace NaN with ''
    for col in ("R1_file", "R2_file"):
        if col not in df.columns:
            df[col] = ""
        else:
            df[col] = df[col].astype("string").fillna("")

    # Populate
    for idx, row in df.iterrows():
        seqid = str(row.get("SeqID", "")).strip()

        # Find matching forward and reverse reads
        forwards = fnmatch.filter(blob_filenames, seqid + "*_R1*.fastq.gz")
        # Remove trimmed, repaired, corrected, or otherwise modified reads
        # from consideration
        forwards = [
            f
            for f in forwards
            if not any(x in f for x in ["trimmed", "repaired", "corrected"])
        ]

        # Find matching reverse reads
        reverses = fnmatch.filter(blob_filenames, seqid + "*_R2*.fastq.gz")
        # Remove trimmed, repaired, corrected, or otherwise modified reads
        # from consideration
        reverses = [
            f
            for f in reverses
            if not any(x in f for x in ["trimmed", "repaired", "corrected"])
        ]

        # Only write into blank cells (after the fillna() above a blank cell is
        # exactly the empty string)
        if df.at[idx, "R1_file"] == "":
            if len(forwards) == 1:
                df.at[idx, "R1_file"] = forwards[0]
            elif len(forwards) > 1:
                df.at[idx, "R1_file"] = ";".join(forwards)
        if df.at[idx, "R2_file"] == "":
            if len(reverses) == 1:
                df.at[idx, "R2_file"] = reverses[0]
            elif len(reverses) > 1:
                df.at[idx, "R2_file"] = ";".join(reverses)

        if len(forwards) != 1 or len(reverses) != 1:
            sequencing_run.errors.append(
                f"read‑pair problem for {seqid}: forwards={forwards}, "
                f"reverses={reverses}"
            )

    # Write back and upload
    try:
        df.to_csv(csv_path, index=False)
        upload_blob_from_path(
            container_name=container_name,
            blob_name=os.path.join("reports", csv_name),
            file_path=csv_path,
            blob_service_client=blob_service_client,
        )

    except Exception as exc:  # pragma: no cover
        sequencing_run.errors.append(
            f"error writing/uploading {csv_name}: {exc}"
        )
    sequencing_run.save()


def escape_ansi(line):
    """Remove ANSI escape characters from a string.

    Args:
        line: Text that may contain ANSI escape sequences.

    Returns:
        The input text with ANSI escape sequences removed.
    """
    # Use a regular expression to compile ANSI escape characters
    ansi_escape = re.compile(r"(\x9B|\x1B\[)[0-?]*[ -\/]*[@-~]")

    # Substitute the escape characters with an empty string
    return ansi_escape.sub("", line)


def _update_run_percentage(sequencing_run, progress_message):
    """Persist the configured percentage for a recognized pipeline message.

    Args:
        sequencing_run: Run whose completion percentage is updated.
        progress_message: Latest COWBAT progress message.
    """
    progress_map = os.path.join(
        os.path.dirname(__file__),
        "cowbat_percent_complete.json",
    )
    with open(progress_map, "r", encoding="utf-8") as progress_file:
        progress_entries = json.load(progress_file)

    for entry in progress_entries:
        if entry["message"] == progress_message:
            sequencing_run.percent_complete = Decimal(
                str(entry["percent_complete"])
            )
            return


def check_cowbat_progress(
    batch_client, batch_job_name, batch_task_name, sequencing_run
):
    """Read task files and update run progress and downloaded output files.

    Args:
        batch_client: Provider-neutral Batch service client.
        batch_job_name: Identifier of the Batch job.
        batch_task_name: Identifier of the Batch task.
        sequencing_run: Run whose progress, errors, and files are updated.
    """
    # Ensure that the model status is set to "Processing"
    sequencing_run.status = "Processing"
    sequencing_run.save()
    node_files = batch_client.file.list_from_task(
        job_id=batch_job_name, task_id=batch_task_name, recursive=True
    )

    # Initialize dictionaries to hold the contents of the files and the
    # text files
    contents = {}
    text_files = {}

    # Create an output directory for the files
    out_dir = os.path.join(
        "olc_webportalv2", "media", "cowbat", batch_job_name
    )
    os.makedirs(out_dir, exist_ok=True)
    try:
        for node_file in node_files:
            # Stderr.txt file
            if "stderr" in node_file.name:
                try:
                    contents[node_file.name] = batch_client.file.get_from_task(
                        job_id=batch_job_name,
                        task_id=batch_task_name,
                        file_path=node_file.name,
                    )
                    text_files[node_file.name] = (
                        batch_client.file.get_from_task(
                            job_id=batch_job_name,
                            task_id=batch_task_name,
                            file_path=node_file.name,
                        )
                    )
                except Exception as exc:
                    sequencing_run.errors.append("stderr issue:")
                    sequencing_run.errors.append(str(exc))
                    sequencing_run.save()
            elif (
                "log" in node_file.name
                or "err" in node_file.name
                or "metadata.json" in node_file.name
            ):
                try:
                    text_files[node_file.name] = (
                        batch_client.file.get_from_task(
                            job_id=batch_job_name,
                            task_id=batch_task_name,
                            file_path=node_file.name,
                        )
                    )
                except Exception as exc:
                    sequencing_run.errors.append(
                        "log/err/metadata.json issue:"
                    )
                    sequencing_run.errors.append(str(exc))
                    sequencing_run.save()
            elif "reports" in node_file.name and not node_file.name.endswith(
                "reports"
            ):
                try:
                    text_files[node_file.name] = (
                        batch_client.file.get_from_task(
                            job_id=batch_job_name,
                            task_id=batch_task_name,
                            file_path=node_file.name,
                        )
                    )
                except Exception as exc:
                    sequencing_run.errors.append("Reports issue:")
                    sequencing_run.errors.append(node_file.name)
                    sequencing_run.errors.append(text_files)
                    sequencing_run.errors.append(type(exc))
                    sequencing_run.errors.append(str(exc))
                    sequencing_run.save()
    except BatchServiceError as exc:
        sequencing_run.errors.append("Azure error:")
        sequencing_run.errors.append(str(exc))
        sequencing_run.save()

    # Otherwise, update the model
    for file_name, content_object in contents.items():
        for content_chunk in content_object:
            try:
                clean_line = escape_ansi(line=content_chunk.decode())
                final_line = clean_line.split("\n")[-2]
                status = " ".join(final_line.split(" ")[2:])
                sequencing_run.progress = status
                _update_run_percentage(
                    sequencing_run=sequencing_run,
                    progress_message=status,
                )
                sequencing_run.save()
            except Exception as exc:
                sequencing_run.errors.append("Update model error:")
                sequencing_run.errors.append(str(exc))
                sequencing_run.save()
    # Save the files
    try:
        for file_name, content_object in text_files.items():
            # The get_blob_to_path method gets angry if the containing folder
            # doesn't already exist
            parent_dir = os.path.split(file_name)[-2]
            os.makedirs(os.path.join(out_dir, parent_dir), exist_ok=True)
            with open(
                os.path.join(out_dir, parent_dir, os.path.basename(file_name)),
                "w",
                encoding="utf-8",
            ) as text_output:
                for content_chunk in content_object:
                    text_output.write(content_chunk.decode())
    except Exception as exc:
        sequencing_run.errors.append("Saving file error:")
        sequencing_run.errors.append(str(exc))
        sequencing_run.save()


def check_cowbat_tasks():
    """
    This function checks the status of cowbat tasks and handles
    errors and task completion accordingly.

    No parameters are required as the function operates on global
    AzureTask objects.
    """
    # Check for completed cowbat runs
    azure_tasks = AzureTask.objects.filter()

    # Create batch client to check on the status of runs
    batch_client = create_batch_client()

    for azure_task in azure_tasks:
        sequencing_run = SequencingRun.objects.get(
            pk=azure_task.sequencing_run.pk
        )
        batch_job_name = sequencing_run.job_id

        if sequencing_run.workflow_state == "ready":
            handle_task_completion(
                batch_client=batch_client,
                sequencing_run=sequencing_run,
                batch_job_name=batch_job_name,
                azure_task_id=azure_task.id,
            )
            continue

        if (
            sequencing_run.workflow_state == "processing"
            and sequencing_run.failure_stage == "cleanup"
        ):
            AzureTask.objects.filter(id=azure_task.id).delete()
            continue

        try:
            cloud_tasks = list(batch_client.task.list(batch_job_name))
        except BatchServiceError as exc:
            if (
                exc.status_code == 404
                and sequencing_run.status == "Resize Error"
            ):
                _mark_resize_failure(
                    batch_client=batch_client,
                    sequencing_run=sequencing_run,
                    batch_job_name=batch_job_name,
                    azure_task_id=azure_task.id,
                    message="Batch job disappeared after a pool resize error.",
                )
                continue
            sequencing_run.errors.append("Running task error:")
            sequencing_run.errors.append(str(exc))
            sequencing_run.save()
            continue

        if not cloud_tasks:
            sequencing_run.errors.append("Batch job has no tasks to monitor.")
            sequencing_run.save()
            continue

        if all(cloudtask.state == "completed" for cloudtask in cloud_tasks):
            handle_task_completion(
                batch_client=batch_client,
                sequencing_run=sequencing_run,
                batch_job_name=batch_job_name,
                azure_task_id=azure_task.id,
            )
        else:
            handle_incomplete_tasks(
                batch_client=batch_client,
                sequencing_run=sequencing_run,
                batch_job_name=batch_job_name,
                azure_task_id=azure_task.id,
            )


def _record_batch_error(sequencing_run, prefix, exc):
    """Append a unique error prefix and message to a sequencing run.

    Args:
        sequencing_run: Run whose error list is updated.
        prefix: Short category label for the error.
        exc: Exception or error value to record.
    """
    prefix = f"{prefix}:"
    message = str(exc)
    if prefix not in sequencing_run.errors:
        sequencing_run.errors.append(prefix)
    if message not in sequencing_run.errors:
        sequencing_run.errors.append(message)
    sequencing_run.save(update_fields=["errors"])


def _delete_batch_resources(
    batch_client,
    sequencing_run,
    batch_job_name,
):
    """Delete the COWBAT job and pool, treating missing resources as deleted.

    Args:
        batch_client: Provider-neutral Batch service client.
        sequencing_run: Run containing the associated pool identifier.
        batch_job_name: Identifier of the job and default pool.

    Returns:
        Whether both Batch resources are confirmed deleted.
    """
    deletions = (
        (
            "Terminating job error",
            lambda: batch_client.job.delete(job_id=batch_job_name),
        ),
        (
            "Terminating pool error",
            lambda: batch_client.pool.delete(
                pool_id=sequencing_run.pool_id or batch_job_name
            ),
        ),
    )
    deleted = True
    for error_prefix, delete_resource in deletions:
        try:
            delete_resource()
        except BatchServiceError as exc:
            if exc.status_code == 404:
                continue
            _record_batch_error(sequencing_run, error_prefix, exc)
            deleted = False
    return deleted


def _mark_resize_failure(
    batch_client,
    sequencing_run,
    batch_job_name,
    azure_task_id,
    message,
):
    """Record a terminal pool-resize failure and complete cleanup.

    Args:
        batch_client: Provider-neutral Batch service client.
        sequencing_run: Run whose resize failure is recorded.
        batch_job_name: Identifier of the Batch job.
        azure_task_id: Local AzureTask record identifier.
        message: Failure message to append to the run.
    """
    if message not in sequencing_run.errors:
        sequencing_run.errors.append(message)
    sequencing_run.status = "Error"
    sequencing_run.workflow_state = "ready"
    sequencing_run.failure_stage = "submission"
    sequencing_run.task_finished_at = datetime.now(timezone.utc)
    sequencing_run.save()
    handle_task_completion(
        batch_client=batch_client,
        sequencing_run=sequencing_run,
        batch_job_name=batch_job_name,
        azure_task_id=azure_task_id,
    )


def handle_task_completion(
    batch_client, sequencing_run, batch_job_name, azure_task_id
):
    """Reconcile completed task results and finalize the sequencing run.

    Args:
        batch_client: Provider-neutral Batch service client.
        sequencing_run: Run associated with the completed Batch job.
        batch_job_name: Identifier of the Batch job.
        azure_task_id: Local AzureTask record identifier.
    """
    if sequencing_run.workflow_state != "ready":
        try:
            cloud_tasks = list(batch_client.task.list(batch_job_name))
        except BatchServiceError as exc:
            _record_batch_error(sequencing_run, "Terminating task error", exc)
            return

        if not cloud_tasks:
            _record_batch_error(
                sequencing_run,
                "Batch task listing error",
                "No Batch tasks were returned for a completed job.",
            )
            return

        exit_codes = []
        for cloudtask in cloud_tasks:
            execution_info = cloudtask.execution_info
            exit_code = (
                execution_info.exit_code
                if execution_info is not None
                else None
            )
            if exit_code is None:
                _record_batch_error(
                    sequencing_run,
                    "Batch task exit-code error",
                    f"Task {cloudtask.id} has no recorded exit code.",
                )
                return
            exit_codes.append(exit_code)

        sequencing_run.exit_code = next(
            (code for code in exit_codes if code != 0),
            0,
        )
        sequencing_run.workflow_state = "ready"
        sequencing_run.task_finished_at = datetime.now(timezone.utc)
        if sequencing_run.exit_code == 0:
            sequencing_run.failure_stage = ""
        else:
            sequencing_run.status = "Error"
            sequencing_run.failure_stage = "analysis"
            if "Exit code bad" not in sequencing_run.errors:
                sequencing_run.errors.append("Exit code bad")
        sequencing_run.save()

    exit_codes_good = (
        sequencing_run.exit_code == 0
        and sequencing_run.failure_stage != "submission"
    )
    if not _delete_batch_resources(
        batch_client=batch_client,
        sequencing_run=sequencing_run,
        batch_job_name=batch_job_name,
    ):
        return

    if exit_codes_good:
        try:
            with transaction.atomic():
                SequencingRun.objects.filter(pk=sequencing_run.pk).update(
                    workflow_state="processing",
                    failure_stage="cleanup",
                )
                cowbat_cleanup.apply_async(
                    queue="cowbat", args=(sequencing_run.pk,)
                )
        except Exception as exc:
            sequencing_run.workflow_state = "ready"
            sequencing_run.failure_stage = ""
            _record_batch_error(sequencing_run, "Clean-up error", exc)
            return
    else:
        sequencing_run.status = "Error"
        sequencing_run.workflow_state = "error"
        if not sequencing_run.failure_stage:
            sequencing_run.failure_stage = "analysis"
        sequencing_run.save(
            update_fields=[
                "status",
                "workflow_state",
                "failure_stage",
            ]
        )

    try:
        # Delete task, so we don't have to keep checking up on it.
        AzureTask.objects.filter(id=azure_task_id).delete()
    except Exception as exc:
        sequencing_run.errors.append("AzureTask deletion error:")
        sequencing_run.errors.append(str(exc))
        sequencing_run.save()


def handle_incomplete_tasks(
    batch_client, sequencing_run, batch_job_name, azure_task_id
):
    """
    Handle the case when tasks are not complete.

    Parameters:
    batch_client (BatchServiceClient): The Azure Batch client.
    sequencing_run (SequencingRun): The sequencing run object.
    batch_job_name (str): The name of the batch job.
    azure_task_id (int): The ID of the Azure task.
    """
    # Locate all the batch pools
    try:
        pools = list(batch_client.pool.list())
    except BatchServiceError as exc:
        _record_batch_error(sequencing_run, "Pool listing error", exc)
        return

    pool = next(
        (candidate for candidate in pools if candidate.id == batch_job_name),
        None,
    )
    if pool is None:
        if sequencing_run.status == "Resize Error":
            _mark_resize_failure(
                batch_client=batch_client,
                sequencing_run=sequencing_run,
                batch_job_name=batch_job_name,
                azure_task_id=azure_task_id,
                message="Batch pool is missing after a resize error.",
            )
        else:
            _record_batch_error(
                sequencing_run,
                "Batch pool lookup error",
                f"Pool {batch_job_name} is not present.",
            )
        return

    if pool.resize_errors:
        resize_result = retry_failed_pool_resize(
            batch_client=batch_client,
            pool_id=sequencing_run.pool_id or batch_job_name,
        )
        action = resize_result["action"]
        if action in (
            "resize_retried",
            "retry_throttled",
            "resize_in_progress",
        ):
            if action == "resize_retried":
                sequencing_run.task_retry_count += 1
            sequencing_run.status = "Processing"
            sequencing_run.workflow_state = "processing"
            sequencing_run.save(
                update_fields=[
                    "status",
                    "workflow_state",
                    "task_retry_count",
                ]
            )
            return
        if action == "nodes_available":
            check_cowbat_progress(
                batch_client,
                batch_job_name,
                sequencing_run.task_id,
                sequencing_run,
            )
            return
        if action in (
            "inspection_failed",
            "resize_request_failed",
            "unsupported_allocation_state",
        ):
            _record_batch_error(
                sequencing_run,
                "Pool resize recovery error",
                resize_result.get("message", action),
            )
            return
        _mark_resize_failure(
            batch_client=batch_client,
            sequencing_run=sequencing_run,
            batch_job_name=batch_job_name,
            azure_task_id=azure_task_id,
            message=(
                f"pool resize failed ({action}): "
                f"{resize_result.get('resize_errors', pool.resize_errors)}"
            ),
        )
        return

    check_cowbat_progress(
        batch_client, batch_job_name, sequencing_run.task_id, sequencing_run
    )


def check_tree_tasks() -> None:
    """
    Check the status of tree tasks and handle their completion or failure.
    """
    # Fetch all tree tasks
    tree_tasks = TreeAzureRequest.objects.filter()

    # Create a batch client using shared key credentials
    batch_client = create_batch_client()

    # Iterate over each tree task
    for tree_task in tree_tasks:
        # Fetch the corresponding tree object
        tree_object = Tree.objects.get(pk=tree_task.tree_request.pk)
        if tree_object.status == "Complete":
            TreeAzureRequest.objects.filter(id=tree_task.id).delete()
            continue

        # Construct the batch job name
        batch_job_name = f"tree-{tree_task.tree_request.pk}"

        try:
            # Check if all tasks related to this job have completed
            cloud_tasks = list(batch_client.task.list(batch_job_name))
        except BatchServiceError:
            # If job doesn't exist, update status to 'Error' and delete
            # the task
            Tree.objects.filter(pk=tree_task.tree_request.pk).exclude(
                status="Complete"
            ).update(status="Error")
            TreeAzureRequest.objects.filter(id=tree_task.id).delete()
            continue

        if not cloud_tasks:
            logger.error("Tree Batch job %s contains no tasks", batch_job_name)
            batch_client.job.delete(job_id=batch_job_name)
            batch_client.pool.delete(pool_id=batch_job_name)
            Tree.objects.filter(pk=tree_task.tree_request.pk).update(
                status="Error"
            )
            TreeAzureRequest.objects.filter(id=tree_task.id).delete()
            continue

        tasks_completed = all(
            task.state == "completed" for task in cloud_tasks
        )

        # If tasks have completed, check if they were successful
        if tasks_completed:
            exit_codes_good = all(
                task.execution_info.exit_code == 0
                for task in cloud_tasks
            )
            if not exit_codes_good:
                logger.error(
                    "Tree Batch job %s failed: %s",
                    batch_job_name,
                    [
                        (task.id, task.execution_info.exit_code)
                        for task in cloud_tasks
                    ],
                )

            if exit_codes_good:
                blob_client = get_storage_client()

                download_container(
                    blob_service_client=blob_client,
                    container_name=batch_job_name,
                    output_dir=os.path.join("olc_webportalv2", "media"),
                )

                # Open the tree file and read the first line
                tree_file = os.path.join(
                    "olc_webportalv2",
                    "media",
                    f"tree-{tree_object.pk}",
                    "mash.tree",
                )
                if not os.path.isfile(tree_file):
                    logger.error(
                        "Tree Batch job %s succeeded without producing %s",
                        batch_job_name,
                        tree_file,
                    )
                    tree_object.status = "Error"
                    tree_object.save()
                    TreeAzureRequest.objects.filter(id=tree_task.id).delete()
                    continue
                with open(tree_file, "r", encoding="utf-8") as f:
                    tree_string = f.readline()

                # If there are diversitree strains, get their names
                if (
                    tree_object.number_diversitree_strains
                    and tree_object.number_diversitree_strains > 0
                ):
                    diverse_strains = strainchoosr.pd_greedy(
                        tree=ete3.Tree(tree_file),
                        number_tips=tree_object.number_diversitree_strains,
                        starting_strains=[],
                    )
                    tree_object.seqids_diversitree = (
                        strainchoosr.get_leaf_names_from_nodes(diverse_strains)
                    )

                # Update the tree object and save it
                tree_object.newick_tree = tree_string.rstrip().replace("'", "")
                tree_object.save()

                # Delete the containers related to this tree task
                for suffix in ["-input", "-output"]:
                    try:
                        blob_client.delete_container(
                            f"tree-{tree_object.pk}{suffix}"
                        )
                    except StorageServiceError as exc:
                        if exc.status_code != 404:
                            raise
                        pass

                # Prepare the output folder and remove the batch config file
                tree_output_folder = os.path.join(
                    "olc_webportalv2", "media", f"tree-{tree_object.pk}"
                )
                batch_config = os.path.join(
                    tree_output_folder, "batch_config.txt"
                )
                if os.path.isfile(batch_config):
                    os.remove(batch_config)

                # Create a variable to store the zip path
                zip_path = f"{tree_output_folder}.zip"

                # Zip the output folder and upload it to the cloud
                shutil.make_archive(
                    tree_output_folder, "zip", tree_output_folder
                )
                tree_result_container = f"tree-{tree_object.pk}"

                # Upload the zip file to the cloud and generate a SAS URL for download
                upload_blob_from_path(
                    blob_service_client=blob_client,
                    container_name=tree_result_container,
                    blob_name=os.path.basename(zip_path),
                    file_path=zip_path,
                )
                sas_url = generate_download_link(
                    blob_service_client=blob_client,
                    container_name=tree_result_container,
                    blob_name=os.path.basename(zip_path),
                    expiry=7,
                )

                # Remove the output folder and the zip file
                shutil.rmtree(tree_output_folder)
                zip_folder = os.path.join(
                    "olc_webportalv2", "media", f"{batch_job_name}.zip"
                )
                if os.path.isfile(zip_folder):
                    os.remove(zip_folder)

                # Update the tree object and save it
                tree_object.download_link = sas_url
                tree_object.status = "Complete"
                tree_object.save()
            else:
                # If the tasks were not successful, update the status to
                # 'Error'
                Tree.objects.filter(pk=tree_task.tree_request.pk).update(
                    status="Error"
                )

            # Delete the task to avoid iterating over it again
            TreeAzureRequest.objects.filter(id=tree_task.id).delete()


def check_amr_summary_tasks():
    """
    Check the status of AMR summary tasks in Azure Batch Service.
    Update the status of tasks and perform necessary cleanup.
    """
    # Fetch all AMR summary tasks
    amr_summary_tasks = AMRAzureRequest.objects.filter()

    # Create a batch client using shared key credentials
    batch_client = create_batch_client()

    # Iterate over each AMR summary task
    for amr_task in amr_summary_tasks:
        # Fetch the corresponding AMR summary object
        amr_object = AMRSummary.objects.get(pk=amr_task.amr_request.pk)
        if amr_object.status == "Complete":
            AMRAzureRequest.objects.filter(id=amr_task.id).delete()
            continue

        # Construct the batch job name
        batch_job_name = f"amrsummary-{amr_task.amr_request.pk}"

        # Assume all tasks related to this job have completed
        try:
            # Check if all tasks related to this job have completed
            cloud_tasks = list(batch_client.task.list(batch_job_name))
        # If job doesn't exist, update status to 'Error' and delete the task
        except BatchServiceError:
            AMRSummary.objects.filter(
                pk=amr_task.amr_request.pk
            ).exclude(status="Complete").update(status="Error")
            AMRAzureRequest.objects.filter(id=amr_task.id).delete()
            continue

        if not cloud_tasks:
            logger.error(
                "AMR Batch job %s contains no tasks", batch_job_name
            )
            batch_client.job.delete(job_id=batch_job_name)
            batch_client.pool.delete(pool_id=batch_job_name)
            AMRSummary.objects.filter(pk=amr_task.amr_request.pk).update(
                status="Error"
            )
            AMRAzureRequest.objects.filter(id=amr_task.id).delete()
            continue

        tasks_completed = all(
            cloudtask.state == "completed" for cloudtask in cloud_tasks
        )

        # If tasks have completed, check if they were successful
        if tasks_completed:
            exit_codes_good = all(
                cloudtask.execution_info.exit_code == 0
                for cloudtask in cloud_tasks
            )
            if not exit_codes_good:
                logger.error(
                    "AMR Batch job %s failed: %s",
                    batch_job_name,
                    [
                        (cloudtask.id, cloudtask.execution_info.exit_code)
                        for cloudtask in cloud_tasks
                    ],
                )

            if exit_codes_good:
                blob_client = get_storage_client()

                download_container(
                    blob_service_client=blob_client,
                    container_name=batch_job_name,
                    output_dir="olc_webportalv2/media",
                )

                output_dir = f"olc_webportalv2/media/{batch_job_name}"
                if os.path.isfile(
                    os.path.join(output_dir, "batch_config.txt")
                ):
                    os.remove(os.path.join(output_dir, "batch_config.txt"))
                report_path = os.path.join(
                    output_dir, "sequences", "reports", "amr_summary.csv"
                )
                if not os.path.isfile(report_path):
                    logger.error(
                        "AMR Batch job %s succeeded without producing %s",
                        batch_job_name,
                        report_path,
                    )
                    amr_object.status = "Error"
                    amr_object.save()
                    AMRAzureRequest.objects.filter(id=amr_task.id).delete()
                    batch_client.job.delete(job_id=batch_job_name)
                    batch_client.pool.delete(pool_id=batch_job_name)
                    continue
                shutil.make_archive(output_dir, "zip", output_dir)

                amr_result_container = f"amrsummary-{amr_object.pk}"

                # Generate a SAS URL for the zip file and update the
                # AMRSummary object with the download link
                upload_blob_from_path(
                    blob_service_client=blob_client,
                    container_name=amr_result_container,
                    blob_name=os.path.basename(f"{output_dir}.zip"),
                    file_path=f"{output_dir}.zip",
                )

                sas_url = generate_download_link(
                    blob_service_client=blob_client,
                    container_name=amr_result_container,
                    blob_name=os.path.basename(f"{output_dir}.zip"),
                    expiry=7,
                )

                # Populate the AMRDetail model with results
                seq_amr_dict = {}
                for seqid in amr_object.seqids:
                    seq_amr_dict[seqid] = {}
                # Open the AMR summary CSV file
                with open(report_path, encoding="utf-8") as csvfile:
                    # Create a CSV dictionary reader
                    reader = csv.DictReader(csvfile)

                    # Iterate over each row in the CSV file
                    for row in reader:
                        # Extract the sequence ID, gene, and location from
                        # the row
                        seqid = row["Strain"]
                        gene = row["Gene"]
                        location = row["Location"]

                        # If the sequence ID is not already in the dictionary,
                        # add it
                        if seqid not in seq_amr_dict:
                            seq_amr_dict[seqid] = {}

                        # Add the gene and its location to the dictionary for
                        # this sequence ID
                        seq_amr_dict[seqid][gene] = location

                # Iterate over each sequence ID and its associated AMR results
                # in the dictionary
                for seqid, amr_results in seq_amr_dict.items():
                    # Create a new AMRDetail object for each sequence ID
                    AMRDetail.objects.create(
                        amr_request=amr_object,
                        seqid=seqid,
                        amr_results=amr_results,
                    )

                # Cleanup
                shutil.rmtree(output_dir)
                os.remove(output_dir + ".zip")
                amr_object.download_link = sas_url
                amr_object.status = "Complete"
                amr_object.save()

            else:
                amr_object.status = "Error"
                amr_object.save()

            # Keep Batch outputs available until finalization succeeds.
            batch_client.job.delete(job_id=batch_job_name)
            batch_client.pool.delete(pool_id=batch_job_name)

            # Delete the task
            AMRAzureRequest.objects.filter(id=amr_task.id).delete()


def check_vir_typer_tasks():
    """
    Check the status of VirusTyper tasks.
    """

    # Get all VirTyper tasks
    vir_typer_tasks = VirTyperAzureRequest.objects.filter()

    # Set up Batch service client
    batch_client = create_batch_client()

    # Iterate over each VirTyper task
    for sub_task in vir_typer_tasks:
        vir_typer_task = VirTyperProject.objects.get(
            pk=sub_task.project_name.pk
        )
        if vir_typer_task.status in {"Complete", "Error"}:
            VirTyperAzureRequest.objects.filter(id=sub_task.id).delete()
            continue
        batch_job_name = VirTyperProject.objects.get(
            pk=vir_typer_task.pk
        ).container_namer()

        try:
            cloud_tasks = list(batch_client.task.list(batch_job_name))
        except BatchServiceError:
            logger.exception(
                "Could not retrieve VirTyper Batch tasks for project %s",
                vir_typer_task.pk,
            )
            VirTyperProject.objects.filter(pk=vir_typer_task.pk).exclude(
                status="Complete"
            ).update(status="Error")
            VirTyperAzureRequest.objects.filter(id=sub_task.id).delete()
            continue
        except Exception:
            logger.exception(
                "Unexpected error retrieving VirTyper Batch tasks for "
                "project %s",
                vir_typer_task.pk,
            )
            VirTyperProject.objects.filter(pk=vir_typer_task.pk).exclude(
                status="Complete"
            ).update(status="Error")
            VirTyperAzureRequest.objects.filter(id=sub_task.id).delete()
            continue

        if not cloud_tasks:
            logger.error(
                "VirTyper Batch job %s contains no tasks", batch_job_name
            )
            VirTyperProject.objects.filter(pk=vir_typer_task.pk).exclude(
                status="Complete"
            ).update(status="Error")
            VirTyperAzureRequest.objects.filter(id=sub_task.id).delete()
            continue

        if any(cloudtask.state != "completed" for cloudtask in cloud_tasks):
            continue

        exit_codes_good = all(
            cloudtask.execution_info.exit_code == 0
            for cloudtask in cloud_tasks
        )

        if exit_codes_good:
            blob_client = get_storage_client()

            vir_typer_result_container = batch_job_name

            download_container(
                blob_service_client=blob_client,
                container_name=vir_typer_result_container,
                output_dir="olc_webportalv2/media",
            )

            output_dir = os.path.join(
                "olc_webportalv2", "media", batch_job_name
            )

            # Remove batch_config.txt if it exists
            batch_config_path = os.path.join(output_dir, "batch_config.txt")
            if os.path.isfile(batch_config_path):
                os.remove(batch_config_path)

            # Avoid including a previous archive when retrying finalization.
            previous_archive = os.path.join(
                output_dir, os.path.basename(output_dir + ".zip")
            )
            if os.path.isfile(previous_archive):
                os.remove(previous_archive)

            # Create a zip archive of the output directory
            shutil.make_archive(output_dir, "zip", output_dir)

            # Read in the JSON output
            json_output = os.path.join(output_dir, "virus_typer_outputs.json")
            with open(json_output, "r", encoding="utf-8") as json_report:
                vir_typer_task.report = json.dumps(json.load(json_report))

            # Upload the zip file to the cloud and generate a SAS URL for
            # download
            upload_blob_from_path(
                blob_service_client=blob_client,
                container_name=vir_typer_result_container,
                blob_name=os.path.basename(output_dir + ".zip"),
                file_path=output_dir + ".zip",
            )
            sas_url = generate_download_link(
                blob_service_client=blob_client,
                container_name=vir_typer_result_container,
                blob_name=os.path.basename(output_dir + ".zip"),
                expiry=7,
            )

            vir_typer_task.download_link = sas_url
            vir_typer_task.status = "Complete"
            vir_typer_task.save()

        else:
            VirTyperProject.objects.filter(pk=vir_typer_task.pk).exclude(
                status="Complete"
            ).update(status="Error")

        # Remove the tracker before slow cleanup so another monitor pass
        # cannot downgrade a completed project if the Batch job disappears.
        VirTyperAzureRequest.objects.filter(id=sub_task.id).delete()

        if exit_codes_good:
            # Clean up local output files after the report is persisted.
            shutil.rmtree(output_dir)
            os.remove(output_dir + ".zip")

        # Delete Batch resources only after result processing has finished.
        try:
            batch_client.job.delete(job_id=batch_job_name)
        except BatchServiceError as exc:
            logger.warning(
                "VirTyper Batch job cleanup failed job=%s: %s",
                batch_job_name,
                exc,
            )
        try:
            batch_client.pool.delete(pool_id=batch_job_name)
        except BatchServiceError as exc:
            logger.warning(
                "VirTyper Batch pool cleanup failed pool=%s: %s",
                batch_job_name,
                exc,
            )



def check_prokka_tasks() -> None:
    """
    Check the status of Prokka tasks and handle them accordingly.
    """
    # Fetch all Prokka tasks
    prokka_tasks = ProkkaAzureRequest.objects.filter()

    # Create credentials for Azure Batch service
    batch_client = create_batch_client()

    # Iterate over each Prokka task
    for prokka_task in prokka_tasks:
        # Fetch the corresponding Prokka object
        prokka_object = ProkkaRequest.objects.get(
            pk=prokka_task.prokka_request.pk
        )

        # Create a job name for the batch
        batch_job_name = f"prokka-{prokka_task.prokka_request.pk}"

        # Assume all tasks are completed
        tasks_completed = True

        try:
            # Check the status of each task in the batch
            for cloud_task in batch_client.task.list(batch_job_name):
                # If any task is not completed, set tasks_completed to False
                if cloud_task.state != "completed":
                    tasks_completed = False
        except BatchServiceError:
            # Handle exceptions
            ProkkaRequest.objects.filter(
                pk=prokka_task.prokka_request.pk
            ).update(status="Error")
            ProkkaAzureRequest.objects.filter(id=prokka_task.id).delete()
            continue

        # If all tasks are completed, handle them
        if tasks_completed:
            handle_completed_tasks(
                batch_client, batch_job_name, prokka_object, prokka_task
            )


def handle_completed_tasks(
    batch_client: BatchServiceClient,
    batch_job_name: str,
    prokka_object: ProkkaRequest,
    prokka_task: ProkkaAzureRequest,
) -> None:
    """Evaluate completed Prokka tasks and clean up Batch resources.

    Args:
        batch_client: Provider-neutral Batch service client.
        batch_job_name: Identifier of the Prokka Batch job.
        prokka_object: Prokka request associated with the job.
        prokka_task: Local record tracking the Batch task.
    """
    # Assume all exit codes are good
    exit_codes_good = True

    # Check the exit code of each task
    for cloud_task in batch_client.task.list(batch_job_name):
        # If any exit code is not 0, set exit_codes_good to False
        if cloud_task.execution_info.exit_code != 0:
            exit_codes_good = False

    # If all exit codes are good, handle successful tasks
    if exit_codes_good:
        handle_successful_tasks(batch_job_name, prokka_object)
    else:
        # Otherwise, set the status of the Prokka object to 'Error'
        prokka_object.status = "Error"
        prokka_object.save()

    try:
        batch_client.job.delete(job_id=batch_job_name)
    except BatchServiceError as exc:
        logger.warning(
            "Prokka Batch job cleanup failed job=%s: %s",
            batch_job_name,
            exc,
        )
    try:
        batch_client.pool.delete(pool_id=batch_job_name)
    except BatchServiceError as exc:
        logger.warning(
            "Prokka Batch pool cleanup failed pool=%s: %s",
            batch_job_name,
            exc,
        )

    # Delete the Prokka task
    ProkkaAzureRequest.objects.filter(id=prokka_task.id).delete()


def handle_successful_tasks(
    batch_job_name: str, prokka_object: ProkkaRequest
) -> None:
    """Package successful Prokka outputs and save a download link.

    Args:
        batch_job_name: Identifier of the Prokka Batch job.
        prokka_object: Prokka request to update with the result URL.
    """
    blob_client = get_storage_client()

    download_container(
        blob_service_client=blob_client,
        container_name=batch_job_name,
        output_dir=os.path.join("olc_webportalv2", "media"),
    )

    # Define the output directory
    output_dir = os.path.join("olc_webportalv2", "media", batch_job_name)

    # If a batch_config.txt file exists, remove it
    if os.path.isfile(os.path.join(output_dir, "batch_config.txt")):
        os.remove(os.path.join(output_dir, "batch_config.txt"))

    # Create a zip archive of the output directory
    shutil.make_archive(output_dir, "zip", output_dir)

    # Define the result container name
    prokka_result_container = f"prokka-result-{prokka_object.pk}"

    # Upload the zip file to the cloud
    upload_blob_from_path(
        blob_service_client=blob_client,
        container_name=prokka_result_container,
        blob_name=os.path.basename(output_dir + ".zip"),
        file_path=output_dir + ".zip",
    )

    # Generate a SAS URL for the zip file
    sas_url = generate_download_link(
        blob_service_client=blob_client,
        container_name=prokka_result_container,
        blob_name=os.path.basename(output_dir + ".zip"),
        expiry=7,
    )

    # Update the Prokka object with the download link and status
    prokka_object.download_link = sas_url
    prokka_object.status = "Complete"
    prokka_object.save()

    # Remove the output directory and the zip file
    shutil.rmtree(output_dir)
    os.remove(output_dir + ".zip")


def get_batch_blast_results(blast_result_file, geneseekr_task):
    """Parse BLAST results and update the GeneSeekr request.

    Args:
        blast_result_file: File containing BLAST results.
        geneseekr_task: GeneSeekr request to update.
    """
    # Parse query sequence to get query IDs
    query_names = [
        query.id
        for query in SeqIO.parse(
            StringIO(geneseekr_task.query_sequence), "fasta"
        )
    ]

    # Update geneseekr_task with query names
    geneseekr_task.gene_targets = query_names
    geneseekr_task.save()

    # Initialize dictionary to track SeqIDs hits for each query gene
    gene_hits = {
        query_name: {seqid: 0.0 for seqid in geneseekr_task.seqids}
        for query_name in query_names
    }

    # Parse BLAST results file
    try:
        blast_results_dict = (
            pd.read_csv(blast_result_file, sep=",").fillna("ND").transpose()
        )
    except pd.errors.ParserError:
        return

    # Update gene_hits with BLAST results
    for _, blast_dict in blast_results_dict.items():
        for query_name in query_names:
            gene_hits[query_name][blast_dict["Strain"]] = blast_dict[
                query_name
            ]

    # Update GeneSeekrDetail objects with BLAST results
    for seqid in geneseekr_task.seqids:
        GeneSeekrDetail.objects.filter(
            geneseekr_request=geneseekr_task,
            seqid=seqid,
        ).delete()
        geneseekr_detail = GeneSeekrDetail.objects.create(
            geneseekr_request=geneseekr_task, seqid=seqid
        )
        geneseekr_detail.geneseekr_results = {
            query: gene_hits[query][seqid] for query in gene_hits
        }
        geneseekr_detail.save()

    # Calculate percentage of non-zero hits for each gene
    for query in gene_hits:
        num_hits = sum(
            1 for seqid in gene_hits[query] if gene_hits[query][seqid] != 0.0
        )
        percent_found = 100 * num_hits / len(geneseekr_task.seqids)
        geneseekr_task.geneseekr_results[query] = percent_found
    geneseekr_task.save()


def _normalize_geneseekr_subject_id(subject_id, gene_targets):
    """Map BLAST subject IDs back to the submitted FASTA target IDs."""
    subject_id = str(subject_id or '').strip()
    normalized_id = subject_id.replace('gb|', '').replace('|', '')
    for candidate in (subject_id, normalized_id):
        if candidate in gene_targets:
            return candidate

    if subject_id.startswith('gnl|BL_ORD_ID|'):
        ordinal = subject_id.rsplit('|', 1)[-1]
        index = int(ordinal) if ordinal.isdecimal() else -1
    elif subject_id.isdecimal():
        index = int(subject_id) - 1
    else:
        return normalized_id

    if 0 <= index < len(gene_targets):
        return gene_targets[index]
    return normalized_id


def get_batch_blast_hits(run_folder, geneseekr_task):
    """Parse BLAST hit files and replace matching GeneSeekr records.

    Args:
        run_folder: Local folder containing BLAST result files.
        geneseekr_task: GeneSeekr request to update.
    """
    columns = [
        "query_id",
        "subject_id",
        "positives",
        "mismatches",
        "gaps",
        "evalue",
        "bit_score",
        "subject_length",
        "alignment_length",
        "query_start",
        "query_end",
        "subject_start",
        "subject_end",
        "percent_match",
        "query_sequence",
        "subject_sequence",
    ]
    gene_targets = [
        query.id
        for query in SeqIO.parse(
            StringIO(geneseekr_task.query_sequence or ''), "fasta"
        )
    ]
    if not gene_targets:
        gene_targets = list(geneseekr_task.gene_targets or [])
    gene_hits = {
        target: {seqid: 0.0 for seqid in geneseekr_task.seqids}
        for target in gene_targets
    }
    mapped_targets = set()

    for seqid in geneseekr_task.seqids:
        results = glob(os.path.join(run_folder, f"{seqid}*.tsv"))[0]

        # Read results into a dictionary
        results_dict = (
            pd.read_csv(
                results,
                names=columns,
                sep="\t",
                usecols=range(len(columns)),
            )
            .fillna("ND")
            .transpose()
        )

        for _, blast_result in results_dict.items():
            if blast_result.query_id == "query_id":
                continue

            # Format contig name
            modified_contig_name = f"{seqid}_{blast_result.query_id}"
            gene_name = _normalize_geneseekr_subject_id(
                blast_result.subject_id, gene_targets
            )
            try:
                percent_identity = float(blast_result.percent_match)
            except (TypeError, ValueError):
                percent_identity = 0.0
            if gene_name in gene_hits:
                mapped_targets.add(gene_name)
                gene_hits[gene_name][seqid] = max(
                    gene_hits[gene_name][seqid], percent_identity
                )

            # Remove any previously populated versions
            TopBlastHit.objects.filter(
                geneseekr_request=geneseekr_task,
                contig_name=modified_contig_name,
                gene_name=gene_name,
            ).delete()

            # Create a new TopBlastHit object
            top_blast_hit = TopBlastHit(
                contig_name=modified_contig_name,
                query_coverage=int(blast_result.alignment_length),
                percent_identity=blast_result.percent_match,
                start_position=blast_result.query_start,
                end_position=blast_result.query_end,
                e_value=blast_result.evalue,
                geneseekr_request=geneseekr_task,
                gene_name=gene_name,
                query_start_position=blast_result.subject_start,
                query_end_position=blast_result.subject_end,
                query_sequence_length=blast_result.subject_length,
            )

            # Save the hit
            top_blast_hit.save()

    if mapped_targets:
        for seqid in geneseekr_task.seqids:
            detail, _ = GeneSeekrDetail.objects.get_or_create(
                geneseekr_request=geneseekr_task,
                seqid=seqid,
            )
            detail_results = dict(detail.geneseekr_results or {})
            for target in mapped_targets:
                detail_results[target] = gene_hits[target][seqid]
            detail.geneseekr_results = detail_results
            detail.save(update_fields=['geneseekr_results'])

        request_results = dict(geneseekr_task.geneseekr_results or {})
        for target in mapped_targets:
            hit_count = sum(
                1
                for identity in gene_hits[target].values()
                if identity != 0.0
            )
            request_results[target] = (
                100 * hit_count / len(geneseekr_task.seqids)
                if geneseekr_task.seqids
                else 0.0
            )
        geneseekr_task.geneseekr_results = request_results
        geneseekr_task.save(update_fields=['geneseekr_results'])


def _populate_benchmark_seqids(
    *, blob_client, geneseekr_request, output_container, run_folder
):
    """
    Download benchmark SEQIDs and store them on a GeneSeekr request.

    The Batch task creates the file dynamically from extracted FASTA
    filenames and copies it to the root of the request container. Reading this
    generated file avoids maintaining static benchmark-ID files in the source
    tree and ensures the request reflects the exact archive that was analysed.

    Args:
        blob_client: Provider-neutral Storage client.
        geneseekr_request (GeneSeekrRequest): Completed benchmark request.
        output_container (str): Request container containing the SEQID file.
        run_folder (str): Local folder used while processing results.

    Returns:
        list: Sorted sequence IDs loaded from the generated file.

    Raises:
        FileNotFoundError: If the generated SEQID blob is missing.
        ValueError: If the generated file does not contain any sequence IDs.
    """
    benchmark_name = normalise_benchmark_name(
        benchmark_name=geneseekr_request.benchmark
    )
    seqids_name = f"{benchmark_name}_seqids.txt"

    if not blob_client.object_exists(output_container, seqids_name):
        raise FileNotFoundError(
            f"Generated benchmark SEQID file is missing: {output_container}/{seqids_name}"
        )

    os.makedirs(run_folder, exist_ok=True)
    local_seqids = os.path.join(run_folder, seqids_name)
    blob_client.download_file(output_container, seqids_name, local_seqids)

    with open(local_seqids, "r", encoding="utf-8") as seqids_object:
        sequence_ids = sorted(
            {line.strip() for line in seqids_object if line.strip()}
        )

    if not sequence_ids:
        raise ValueError(
            f"Generated benchmark SEQID file is empty: {output_container}/{seqids_name}"
        )

    geneseekr_request.seqids = sequence_ids
    geneseekr_request.save(update_fields=["seqids"])
    return sequence_ids


def check_geneseekr_tasks():
    """
    This function checks the status of GeneSeekr tasks and updates their
    status. It also handles errors, cleans up completed tasks, and sends
    emails to users.
    """

    # Get all GeneSeekr tasks
    geneseekr_tasks = GeneSeekrAzureRequest.objects.filter()

    # Create credentials for the batch client
    batch_client = create_batch_client()

    # Iterate over each GeneSeekr task
    for geneseekr_task in geneseekr_tasks:
        # Get the corresponding GeneSeekr request
        geneseekr_request = GeneSeekrRequest.objects.get(
            pk=geneseekr_task.geneseekr_request.pk
        )

        # Create a name for the batch job
        batch_job_name = f"geneseekr-{geneseekr_task.geneseekr_request.pk}"

        # Initialize a flag to check if all tasks have completed
        tasks_completed = True

        # Try to list all tasks for the batch job
        try:
            for cloudtask in batch_client.task.list(batch_job_name):
                # If any task is not completed, set the flag to False
                if cloudtask.state != "completed":
                    tasks_completed = False

        # If an Azure-related error occurs, handle it
        except BatchServiceError:
            GeneSeekrRequest.objects.filter(
                pk=geneseekr_task.geneseekr_request.pk
            ).update(status="Error")
            GeneSeekrAzureRequest.objects.filter(id=geneseekr_task.id).delete()
            continue

        # If a general exception occurs, handle it
        except Exception:
            GeneSeekrRequest.objects.filter(
                pk=geneseekr_task.geneseekr_request.pk
            ).update(status="Error")
            GeneSeekrAzureRequest.objects.filter(id=geneseekr_task.id).delete()
            continue

        # If all tasks have completed, check if they were successful
        if tasks_completed:
            # Initialize a flag to check if all exit codes are 0 (successful)
            exit_codes_good = True

            # Iterate over each task again
            for cloudtask in batch_client.task.list(batch_job_name):
                # If any task's exit code is not 0, set the flag to False
                if cloudtask.execution_info.exit_code != 0:
                    print("Error!", cloudtask.execution_info.exit_code)
                    exit_codes_good = False

            # Delete the batch job and pool to save resources
            batch_client.job.delete(job_id=batch_job_name)
            batch_client.pool.delete(pool_id=batch_job_name)

            # If all exit codes are good, proceed with the next steps
            if exit_codes_good:
                # Define the output container and run folder
                output_container = batch_job_name
                run_folder = os.path.join(
                    "olc_webportalv2", "media", batch_job_name
                )

                blob_client = get_storage_client()

                # Iterate over each blob
                for blob in blob_client.iter_objects(output_container):
                    # If the blob is a CSV report, download it
                    if fnmatch.fnmatch(
                        blob.name,
                        os.path.join("reports", "geneseekr_blastn.csv"),
                    ):
                        download_blob_to_path(
                            container_name=output_container,
                            blob_name=blob.name,
                            file_path=os.path.join(
                                run_folder, os.path.split(blob.name)[1]
                            ),
                            blob_service_client=blob_client,
                        )
                    elif fnmatch.fnmatch(
                        blob.name, os.path.join("reports", "*.tsv")
                    ):
                        download_blob_to_path(
                            container_name=output_container,
                            blob_name=blob.name,
                            file_path=os.path.join(
                                run_folder, os.path.split(blob.name)[1]
                            ),
                            blob_service_client=blob_client,
                        )

                # If the GeneSeekr request is a benchmark, update the seqids
                if geneseekr_request.benchmark:
                    _populate_benchmark_seqids(
                        blob_client=blob_client,
                        geneseekr_request=geneseekr_request,
                        output_container=output_container,
                        run_folder=run_folder,
                    )

                # Get BLAST results and hits
                get_batch_blast_results(
                    blast_result_file=os.path.join(
                        run_folder, "geneseekr_blastn.csv"
                    ),
                    geneseekr_task=geneseekr_request,
                )
                get_batch_blast_hits(
                    run_folder=run_folder, geneseekr_task=geneseekr_request
                )

                # Generate an SAS url with read access that users will be able
                # to use to download their sequences.
                sas_url = generate_download_link(
                    blob_service_client=blob_client,
                    container_name=output_container,
                    blob_name="reports/geneseekr_blastn.xlsx",
                    expiry=7,
                )
                sas_url_sequence = generate_download_link(
                    blob_service_client=blob_client,
                    container_name=output_container,
                    blob_name="reports/geneseekr_blastn.csv",
                    expiry=7,
                )

                # Update request status and download links
                geneseekr_request.download_link = sas_url
                geneseekr_request.download_link_sequence = sas_url_sequence
                geneseekr_request.status = "Complete"
                geneseekr_request.save()

                # Send email to users
                email_list = geneseekr_request.emails_array
                for email in email_list:
                    with recipient_language(email):
                        send_email(
                            subject=_(
                                "Geneseekr Query %(request)s has finished."
                            )
                            % {"request": geneseekr_request},
                            body=_(
                                "This email is to inform you that the "
                                "Geneseekr Query %(request)s has completed "
                                "and is available at the following link "
                                "%(url)s"
                            )
                            % {
                                "request": geneseekr_request,
                                "url": sas_url,
                            },
                            recipient=email,
                        )

                # Finally, do some cleanup
                shutil.rmtree(run_folder)
            else:
                print("Error in exit codes")
                geneseekr_request.status = "Error"
                geneseekr_request.save()

            GeneSeekrAzureRequest.objects.filter(id=geneseekr_task.id).delete()


@shared_task()
def monitor_tasks():
    """
    Keep track of jobs that have been submitted to Azure Batch Service.
    Call each type of task we submit to Batch separately, and have sentry
    tell us if anything goes wrong.
    """
    # Check for completed cowbat runs
    try:
        check_cowbat_tasks()
    except Exception as e:
        capture_exception(e)

    try:
        check_nanopore_tasks()
    except Exception as exc:
        logger.exception(f"Nanopore task monitoring failed: {exc}")
        capture_exception(exc)

    # Also check for Mash tree creation tasks
    try:
        check_tree_tasks()
    except Exception as e:
        capture_exception(e)

    # Next up - AMR summary requests.
    try:
        check_amr_summary_tasks()
    except Exception as e:
        capture_exception(e)
    # VirusTyper!
    try:
        check_vir_typer_tasks()
    except Exception as e:
        logger.exception("VirTyper task monitoring failed: %s", e)
        capture_exception(e)
    # Prokka!
    try:
        check_prokka_tasks()
    except Exception as e:
        capture_exception(e)
    # GeneSeekr!
    try:
        check_geneseekr_tasks()
    except Exception as e:
        capture_exception(e)
    # PrimerVerifier!
    try:
        check_verifier_tasks()
    except Exception as e:
        capture_exception(e)
    # PrimerValidator!
    try:
        check_validator_tasks()
    except Exception as e:
        capture_exception(e)
    # AmpliSeq!
    try:
        check_ampliseq_tasks()
    except Exception as exc:
        capture_exception(exc)
    # COWSNPhR
    try:
        check_cowsnphr_tasks()
    except Exception as exc:
        capture_exception(exc)


def check_sample_sheet_format(
    file_path: str, target_string: str = "[BCLConvert_Data]"
) -> bool:
    """
    Check if a specific string exists in a sample sheet.

    Parameters:
    file_path (str): The path to the sample sheet.
    target_string (str): The string for which to search in the file.

    Returns:
    bool: True if the string is found, False otherwise.
    """
    # Open the file with utf-8 encoding
    with open(file_path, "r", encoding="utf-8") as file:
        # Read the file line by line
        for line in file:
            # Check if the target string is in the current line
            if target_string in line:
                # If found, return True
                return True
    # If the string is not found after reading the whole file, return False
    return False


def convert_sample_sheet(
    nextseq_sample_sheet: str, output_file_path: str
) -> None:
    """
    Convert a NextSeq-style sample sheet to a MiSeq-style sample sheet.

    Parameters:
    next_seq_sample_sheet (str): Path to the NextSeq sample sheet.
    output_file_path (str): Path to the output MiSeq sample sheet.

    Returns:
    None
    """
    # Define constants
    header_section = "[Header]"
    reads_section = "[Reads]"
    settings_section = "[Settings]"
    data_section = "[Data]"
    data_columns = [
        "Sample_ID",
        "Sample_Name",
        "Description",
        "I7_Index_ID",
        "index",
        "I5_Index_ID",
        "index2",
        "Sample_Project",
        "Sample_Plate",
        "Sample_Well",
    ]

    # Load the data frames using the read_sections function
    dataframes = read_sections(file_path=nextseq_sample_sheet)

    # Extract the necessary information
    experiment_name = dataframes["Header"].get("RunName", "")
    forward_read_length = dataframes["Reads"].get("Read1Cycles", "")
    reverse_read_length = dataframes["Reads"].get("Read2Cycles", "")
    adapter = (
        f"{dataframes['BCLConvert_Settings'].get('AdapterRead1', '')}_"
        f"{dataframes['BCLConvert_Settings'].get('AdapterRead2', '')}"
    )

    # Create the MiSeq sample sheet
    with open(output_file_path, "w", encoding="utf-8") as file:
        file.write(f"{header_section}\n")
        file.write(f"Experiment Name,{experiment_name}\n")
        file.write(f"\n{reads_section}\n")
        file.write(f"{forward_read_length}\n")
        file.write(f"{reverse_read_length}\n")
        file.write(f"\n{settings_section}\n")
        file.write(f"adapter,{adapter}\n")
        file.write(f"\n{data_section}\n")
        file.write(",".join(data_columns) + "\n")
        for seq_id, seq_dict in sorted(dataframes["Cloud_Data"].items()):
            description = ""
            i7_index = dataframes["BCLConvert_Data"][seq_id].get("Index")
            i5_index = dataframes["BCLConvert_Data"][seq_id].get("Index2")
            sample_project = ""
            sample_plate = seq_dict.get("ProjectName", "")
            sample_well = ""
            file.write(
                f"{seq_id},{seq_id},{description},{i7_index},{i7_index},"
                f"{i5_index},{i5_index},{sample_project},{sample_plate},"
                f"{sample_well}\n"
            )


def read_sections(file_path: str) -> dict:
    """
    Read a CSV file with different sections into separate DataFrames.

    Parameters:
    file_path (str): The path to the CSV file.

    Returns:
    dict: A dictionary where the keys are the section names and the values
          are dictionaries with key-value pairs of header name and
          corresponding cell value.
    """

    # Check if the file exists
    if not os.path.exists(file_path):
        # If the file does not exist, raise an error
        raise FileNotFoundError(f"The file {file_path} does not exist.")

    # Open the file in read mode with utf-8 encoding
    with open(file_path, "r", encoding="utf-8") as file:
        # Read the entire content of the file
        content = file.read()

    # Split the content into sections
    sections = content.split("[")
    sections = sections[1:]  # Exclude the first empty section

    # Initialize an empty dictionary to store the dataframes
    dataframes = {}

    # Loop through each section
    for section in sections:
        # Split the section into lines
        lines = section.split("\n")
        # Extract the section name from the first line
        section_name = lines[0].replace("]", "").replace(",", "")
        # Join the remaining lines back into a string
        section_data = "\n".join(lines[1:])
        # Read the section data into a dataframe
        # df = pd.read_csv(StringIO(section_data), sep=',', header=None)
        df = pd.read_csv(StringIO(section_data), sep=",", header=None)

        # Check the section name
        if section_name in ["BCLConvert_Data", "Cloud_Data"]:
            # Process 'BCLConvert_Data' or 'Cloud_Data'

            # Transpose the DataFrame so that the values in row 1 become
            # the keys
            df = df.transpose()

            # The first row will become the column names after transposing
            df.columns = df.iloc[0]

            # Drop the first row as it's now the column names
            df = df.drop(df.index[0])

            # Populate the dictionary with the section_name
            dataframes[section_name] = {}

            # Iterate over each column in the DataFrame
            for column_num, column_name in enumerate(df.columns):
                # Iterate over each row in the DataFrame
                for _, row in df.iterrows():
                    # Skip the first column
                    if not column_num:
                        continue
                    # Get the sequence ID from the column name
                    seq_id = column_name
                    # Get the header from the first cell in the row
                    header = row.iloc[0]
                    # Get the cell data
                    data = row[column_name]
                    # If the sequence ID is not already in the dictionary,
                    # add it
                    if seq_id not in dataframes[section_name]:
                        dataframes[section_name][seq_id] = {}
                    # Update the dictionary with the header and cell data
                    dataframes[section_name][seq_id].update({header: data})
        else:
            # Process other sections
            dataframes[section_name] = df.set_index(df.columns[0])[1].to_dict()

    # Return the dictionary of dataframes
    return dataframes


@shared_task
def clean_old_containers(dry_run=None, report_csv=None):
    """Keep the legacy task callable while ensuring no containers are removed."""
    summary = "disabled; no blob containers removed"
    logger.info("Blob container retention is disabled by policy")
    return summary


@shared_task
def clean_old_media():
    """Run the local media retention policy, dry-run by default."""
    dry_run = getattr(settings, "MEDIA_RETENTION_DRY_RUN", True)
    report = clean_local_media(dry_run=dry_run)
    logger.info(
        "%s local media retention: %s",
        "Dry run" if dry_run else "Applied",
        report.summary(),
    )
    return report.summary()


@shared_task
def clean_old_models():
    """Retain analysis history records; file expiry must not delete rows."""
    logger.warning(
        "clean_old_models is deprecated and intentionally retains all history"
    )


NANOPORE_SUBMISSION_MAX_RETRIES = getattr(
    settings, "NANOPORE_SUBMISSION_MAX_RETRIES", 8
)


NANOPORE_SUBMISSION_RETRY_DELAY = getattr(
    settings, "NANOPORE_SUBMISSION_RETRY_DELAY", 60
)


NANOPORE_SUBMISSION_MAX_RETRY_DELAY = getattr(
    settings, "NANOPORE_SUBMISSION_MAX_RETRY_DELAY", 900
)


def _batch_submission_is_retryable(response, response_data):
    """Determine whether a Batch submission failure is transient.

    Args:
        response: HTTP response returned by the Batch service.
        response_data: Parsed response body.

    Returns:
        Whether the response indicates a retryable capacity failure.
    """
    if response_data.get("retryable") is True:
        return True
    if response.status_code == 503 and response_data.get("error_code") == (
        "capacity_unavailable"
    ):
        return True
    error_message = response_data.get("error", "")
    return (
        isinstance(error_message, str)
        and "insufficient capacity" in error_message.lower()
    )


def _nanopore_batch_is_active(run):
    """Return whether one persistent Azure task owns this run.

    Args:
        run: Sequencing run whose processing batches are checked.
    """
    return run.nanopore_processing_batches.filter(
        status__in=("submitting", "submitted", "running"),
        azure_job_id__gt="",
    ).exists()


def _nanopore_collection_blocker(run):
    """Return the oldest generation whose result is not published yet.

    Args:
        run: Sequencing run whose processing batches are checked.
    """
    return (
        run.nanopore_processing_batches.filter(
            status__in=(
                "pending",
                "submitting",
                "submitted",
                "running",
                "published",
            ),
            last_completed_at__isnull=True,
        )
        .order_by("generation", "pk")
        .first()
    )


def _unclaimed_nanopore_files(run):
    """Return uploaded POD5 files that are not assigned to a generation.

    Args:
        run: Sequencing run whose files are queried.
    """
    return NanoporeFile.objects.filter(
        sequencing_run=run,
        status="uploaded",
        processing_batch__isnull=True,
    )


def _schedule_nanopore_collection(run_id, force=False, countdown=0):
    """Schedule collection after the surrounding transaction commits.

    Args:
        run_id: Primary key of the run to collect.
        force: Whether to skip the quiet-window delay.
        countdown: Celery delay before task execution, in seconds.
    """

    def schedule():
        """Queue the collection task after the transaction commits."""
        collect_nanopore_iteration.apply_async(
            queue="cowbat",
            args=(run_id,),
            kwargs={"force": force},
            countdown=countdown,
        )

    transaction.on_commit(schedule)


def _nanopore_result_payload(blob_service, processing_batch):
    """Return one published generation result, or ``None`` if unavailable.

    Args:
        blob_service: Storage client used to retrieve the manifest.
        processing_batch: Generation whose result manifest is checked.
    """
    if not processing_batch.report_url:
        return None
    container_name = getattr(
        settings,
        "NANOPORE_RESULTS_CONTAINER",
        "nanopore-results",
    )
    if not blob_service.object_exists(
        container_name, processing_batch.report_url
    ):
        return None
    payload = json.loads(
        blob_service.download_bytes(
            container_name, processing_batch.report_url
        )
    )
    if not isinstance(payload, dict):
        raise ValueError("Nanopore result must be a JSON object.")
    return payload


def _nanopore_result_identity_error(run, batch_record, payload):
    """Reject stale results before changing database state.

    Args:
        run: Sequencing run expected to own the result.
        batch_record: Processing generation expected to own the result.
        payload: Decoded result manifest.

    Returns:
        An error message for an identity mismatch, or ``None`` if valid.
    """
    try:
        run_id = int(payload.get("run_id"))
        generation = int(payload.get("generation", payload.get("iteration")))
    except (TypeError, ValueError):
        return "Nanopore result has invalid run ID or generation."
    if (
        run_id != run.pk
        or payload.get("run_name") != run.run_name
        or generation != batch_record.generation
    ):
        return (
            f"Nanopore result identity mismatch: expected run {run.pk}, "
            f"generation {batch_record.generation}; found run {run_id}, generation {generation}."
        )
    return None


def _reconcile_nanopore_generation_results(run, blob_service):
    """Persist newly published immutable generation result manifests.

    Args:
        run: Sequencing run whose generations are reconciled.
        blob_service: Storage client used to read result manifests.

    Returns:
        Lists of completed and failed processing batch records.
    """
    completed = []
    failed = []
    batches = run.nanopore_processing_batches.filter(
        status__in=("submitted", "running", "published"),
        last_completed_at__isnull=True,
    ).order_by("generation")
    for batch_record in batches:
        payload = _nanopore_result_payload(blob_service, batch_record)
        if payload is None:
            continue
        identity_error = _nanopore_result_identity_error(
            run, batch_record, payload
        )
        if identity_error:
            batch_record.status = "failed"
            batch_record.error = identity_error
            batch_record.save(update_fields=["status", "error"])
            failed.append(batch_record)
            logger.error(identity_error)
            continue
        result_status = str(payload.get("status", "")).strip().lower()
        exit_code = payload.get("scheduler_exit_code")
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError):
            pass
        # The immutable result manifest describes completion of one
        # scheduler generation, not termination of the persistent Azure
        # wrapper task. Keep finished_at unset until Azure itself reports
        # that the wrapper task reached the Completed state.
        completed_at = django_timezone.now()
        batch_record.report = payload
        batch_record.exit_code = exit_code
        batch_record.last_completed_at = completed_at
        if (
            result_status
            in (
                "complete",
                "completed",
                "success",
                "succeeded",
            )
            and exit_code == 0
        ):
            batch_record.processed_pod5_count = batch_record.pod5_count
            if batch_record.status == "published":
                batch_record.status = "complete"
            completed.append(batch_record)
        else:
            if not batch_record.azure_job_id:
                batch_record.status = "failed"
            batch_record.error = (
                f"Nanopore generation {batch_record.generation} reported status {result_status!r} with "
                f"scheduler exit code {exit_code!r}."
            )
            failed.append(batch_record)
        batch_record.save(
            update_fields=[
                "status",
                "report",
                "exit_code",
                "last_completed_at",
                "processed_pod5_count",
                "error",
            ]
        )
    return completed, failed


def _claim_nanopore_batch(run):
    """Claim all uploaded files in one immutable quiet-window generation.

    Args:
        run: Sequencing run whose unclaimed files are assigned.

    Returns:
        The created processing batch, or ``None`` when no files are waiting.
    """
    files = list(
        NanoporeFile.objects.select_for_update()
        .filter(
            sequencing_run=run,
            status="uploaded",
            processing_batch__isnull=True,
        )
        .order_by("pk")
    )
    if not files:
        return None

    generation = (
        run.nanopore_manifests.order_by("-generation")
        .values_list("generation", flat=True)
        .first()
        or 0
    ) + 1
    manifest_files = [
        {
            "id": nanopore_file.pk,
            "relative_path": nanopore_file.relative_path,
            "blob_name": nanopore_file.blob_name,
            "size_bytes": nanopore_file.size_bytes,
            "sha256": nanopore_file.sha256,
        }
        for nanopore_file in files
    ]
    manifest_json = json.dumps(
        manifest_files,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    manifest = NanoporeManifest.objects.create(
        sequencing_run=run,
        files=manifest_files,
        sha256=hashlib.sha256(manifest_json).hexdigest(),
        generation=generation,
        finalized=True,
    )
    processing_batch = NanoporeProcessingBatch.objects.create(
        sequencing_run=run,
        manifest=manifest,
        generation=generation,
        status="pending",
        pod5_count=len(files),
        report_url=(
            f"runs/{run.run_name}/iterations/iteration-{generation:06d}/manifests/"
            f"iteration-{generation:06d}.json"
        ),
    )
    NanoporeFile.objects.filter(
        pk__in=[nanopore_file.pk for nanopore_file in files]
    ).update(processing_batch=processing_batch)
    return processing_batch


def _write_nanopore_control(run, state):
    """Publish the mutable control state consumed by the Batch wrapper.

    Args:
        run: Sequencing run whose control file is written.
        state: Control state to publish.
    """
    blob_service = get_storage_client()
    container_name = settings.NANOPORE_RAW_CONTAINER
    blob_service.ensure_container(container_name)
    blob_service.upload_bytes(
        container_name,
        f"{run.run_name}/input/control/state.json",
        json.dumps(
            {
                "schema_version": 1,
                "run_id": run.pk,
                "run_name": run.run_name,
                "state": state,
                "updated_at": django_timezone.now().isoformat(),
            },
            sort_keys=True,
        ).encode("utf-8"),
        content_type="application/json",
    )


@shared_task
def collect_nanopore_iteration(sequencing_run_pk, force=False):
    """Claim waiting uploads after the preceding generation is published.

    Files stay uploaded and unclaimed while any earlier generation lacks an
    immutable result manifest. Once that result is published, all accumulated
    files are claimed into one generation. ``force=True`` skips only the quiet
    window; it never bypasses the preceding-generation gate.

    Args:
        sequencing_run_pk: Primary key of the sequencing run to collect.
        force: Whether to skip the quiet-window delay.

    Returns:
        A status dictionary describing the collection decision.
    """
    with transaction.atomic():
        try:
            sequencing_run = SequencingRun.objects.select_for_update().get(
                pk=sequencing_run_pk
            )
        except SequencingRun.DoesNotExist:
            return {
                "status": "ignored",
                "reason": "run does not exist",
                "run_id": sequencing_run_pk,
            }
        if sequencing_run.workflow_state in ("complete", "error"):
            return {
                "status": "ignored",
                "reason": "run is closed",
                "run_id": sequencing_run.pk,
            }

        blocker = _nanopore_collection_blocker(sequencing_run)
        if blocker is not None:
            waiting_count = _unclaimed_nanopore_files(sequencing_run).count()
            return {
                "status": "deferred",
                "reason": "previous iteration result is not published",
                "run_id": sequencing_run.pk,
                "active_batch_id": blocker.pk,
                "active_generation": blocker.generation,
                "active_status": blocker.status,
                "waiting_file_count": waiting_count,
            }

        nanopore_run = sequencing_run.nanopore_run
        if not force and nanopore_run.last_file_seen_at is not None:
            collection_window = getattr(
                settings,
                "NANOPORE_COLLECTION_WINDOW_SECONDS",
                60,
            )
            ready_at = nanopore_run.last_file_seen_at + timedelta(
                seconds=collection_window
            )
            now = django_timezone.now()
            if now < ready_at:
                countdown = max(
                    1,
                    int((ready_at - now).total_seconds()) + 1,
                )
                _schedule_nanopore_collection(
                    sequencing_run.pk,
                    force=False,
                    countdown=countdown,
                )
                return {
                    "status": "deferred",
                    "reason": "collection window is still open",
                    "run_id": sequencing_run.pk,
                    "countdown": countdown,
                }

        processing_batch = _claim_nanopore_batch(sequencing_run)
        if processing_batch is None:
            return {
                "status": "idle",
                "reason": "no unclaimed uploaded files",
                "run_id": sequencing_run.pk,
            }

        sequencing_run.workflow_state = (
            "stopping"
            if sequencing_run.workflow_state == "stopping"
            else "processing"
        )
        sequencing_run.status = "Unprocessed"
        sequencing_run.save(update_fields=["workflow_state", "status"])
        nanopore_run.status = (
            "stopping"
            if sequencing_run.workflow_state == "stopping"
            else "processing"
        )
        nanopore_run.save(update_fields=["status"])
        batch_pk = processing_batch.pk
        generation = processing_batch.generation
        pod5_count = processing_batch.pod5_count
        run_id = sequencing_run.pk

        def publish_or_submit():
            """Queue processing for the generation after commit."""
            submit_nanopore_batch.apply_async(
                queue="cowbat",
                args=(run_id,),
            )

        transaction.on_commit(publish_or_submit)

    logger.info(
        "Collected Nanopore generation run=%s batch=%s generation=%s "
        "pod5_count=%s force=%s",
        sequencing_run_pk,
        batch_pk,
        generation,
        pod5_count,
        force,
    )
    return {
        "status": "queued",
        "run_id": sequencing_run_pk,
        "batch_id": batch_pk,
        "generation": generation,
        "pod5_count": pod5_count,
    }


def _scheduler_csvs(sequencing_run, nanopore_run):
    """Build and persist the scheduler input and sample metadata CSV strings.

    Args:
        sequencing_run: Sequencing run associated with the Nanopore workflow.
        nanopore_run: Nanopore-specific configuration and sample metadata.

    Returns:
        The scheduler input CSV and barcode metadata CSV.
    """
    barcode_values = nanopore_run.barcode_values or [
        int(value.strip())
        for value in settings.NANOPORE_BARCODE_VALUES.split(",")
        if value.strip()
    ]
    samples = (nanopore_run.sample_metadata or {}).get("samples") or [
        {
            "barcode": value,
            "seqid": f"barcode{value:02d}",
            "olnid": f"BARCODE-{value:02d}",
        }
        for value in barcode_values
    ]
    nanopore_run.barcode_kit = (
        nanopore_run.barcode_kit or settings.NANOPORE_BARCODE_KIT
    )
    nanopore_run.barcode_values = barcode_values
    nanopore_run.sample_metadata = {"samples": samples}
    input_csv = (
        "reference,pod5_dir,output_dir,barcode,barcode_values,run_id\n"
        f"{settings.NANOPORE_REFERENCE},"
        "$AZ_BATCH_TASK_WORKING_DIR/source,"
        "$AZ_BATCH_TASK_WORKING_DIR/output,"
        f"{nanopore_run.barcode_kit},"
        f"{','.join(str(value) for value in barcode_values)},"
        f"{sequencing_run.run_name}\n"
    )
    metadata_csv = "Barcode,SEQID,OLNID\n" + "".join(
        f"{sample['barcode']},{sample['seqid']},{sample.get('olnid', '')}\n"
        for sample in sorted(samples, key=lambda item: item["barcode"])
    )
    return input_csv, metadata_csv


@shared_task(bind=True, max_retries=NANOPORE_SUBMISSION_MAX_RETRIES)
def submit_nanopore_batch(self, sequencing_run_pk):
    """Publish a Nanopore generation or submit its persistent Batch task.

    Args:
        self: Bound Celery task instance used for retry handling.
        sequencing_run_pk: Primary key of the sequencing run to submit.
    """
    with transaction.atomic():
        sequencing_run = SequencingRun.objects.select_for_update().get(
            pk=sequencing_run_pk
        )
        publish_only = _nanopore_batch_is_active(sequencing_run)
        processing_batch = (
            sequencing_run.nanopore_processing_batches.filter(status="pending")
            .order_by("generation")
            .first()
        )
        if processing_batch is None:
            return
        if not publish_only:
            if (
                processing_batch.status == "submitted"
                or processing_batch.azure_job_id
            ):
                return
            if (
                processing_batch.status == "submitting"
                and self.request.retries == 0
            ):
                return
        if sequencing_run.workflow_state in ("complete", "error"):
            return
        if not settings.NANOPORE_BATCH_COMMAND:
            processing_batch.status = "failed"
            processing_batch.error = (
                "NANOPORE_BATCH_COMMAND is not configured."
            )
            processing_batch.save(update_fields=["status", "error"])
            sequencing_run.workflow_state = "error"
            sequencing_run.save(update_fields=["workflow_state"])
            return
        if not publish_only:
            processing_batch.status = "submitting"
            processing_batch.error = ""
            processing_batch.save(update_fields=["status", "error"])

    manifest = processing_batch.manifest
    storage_prefix = sequencing_run.run_name
    blob_service = get_storage_client()
    blob_service.ensure_container(settings.NANOPORE_RAW_CONTAINER)
    manifest_prefix = f"{storage_prefix}/input/manifests/input-manifest-v"
    manifest_blob_name = (
        f"{manifest_prefix}{processing_batch.generation:06d}.json"
    )
    control_blob_name = f"{storage_prefix}/input/control/state.json"
    nanopore_run = sequencing_run.nanopore_run
    if not nanopore_run.scheduler_input_csv:
        input_csv, metadata_csv = _scheduler_csvs(sequencing_run, nanopore_run)
        nanopore_run.scheduler_input_csv = input_csv
        nanopore_run.scheduler_metadata_csv = metadata_csv
        nanopore_run.scheduler_input_sha256 = hashlib.sha256(
            input_csv.encode("utf-8")
        ).hexdigest()
        nanopore_run.scheduler_metadata_sha256 = hashlib.sha256(
            metadata_csv.encode("utf-8")
        ).hexdigest()
        nanopore_run.save(
            update_fields=[
                "scheduler_input_csv",
                "scheduler_metadata_csv",
                "scheduler_input_sha256",
                "scheduler_metadata_sha256",
            ]
        )
    barcode_values = nanopore_run.barcode_values
    manifest_payload = {
        "schema_version": 1,
        "run_id": sequencing_run.pk,
        "run_name": sequencing_run.run_name,
        "finalized": manifest.finalized,
        "finalized_at": manifest.created_at.isoformat(),
        "dorado": {
            "model": nanopore_run.dorado_model
            or settings.NANOPORE_DORADO_MODEL,
            "barcode_kit": nanopore_run.barcode_kit,
        },
        "reference": {"path": settings.NANOPORE_REFERENCE},
        "scheduler": {
            "input_blob": f"{storage_prefix}/input/input.csv",
            "metadata_blob": f"{storage_prefix}/input/metadata.csv",
            "input_sha256": nanopore_run.scheduler_input_sha256,
            "metadata_sha256": nanopore_run.scheduler_metadata_sha256,
        },
        "barcodes": [
            {
                "barcode": value,
                "seqid": next(
                    sample["seqid"]
                    for sample in nanopore_run.sample_metadata["samples"]
                    if sample["barcode"] == value
                ),
                "olnid": next(
                    sample.get("olnid", "")
                    for sample in nanopore_run.sample_metadata["samples"]
                    if sample["barcode"] == value
                ),
            }
            for value in barcode_values
        ],
        "files": manifest.files,
    }
    manifest_text = json.dumps(manifest_payload, sort_keys=True)
    logger.info(
        "Publishing Nanopore input manifest run=%s batch=%s generation=%s "
        "status=%s publish_only=%s blob=%s",
        sequencing_run.pk,
        processing_batch.pk,
        processing_batch.generation,
        processing_batch.status,
        publish_only,
        manifest_blob_name,
    )
    try:
        blob_service.upload_bytes(
            settings.NANOPORE_RAW_CONTAINER,
            manifest_blob_name,
            manifest_text.encode("utf-8"),
            content_type="application/json",
        )
        blob_service.upload_bytes(
            settings.NANOPORE_RAW_CONTAINER,
            f"{storage_prefix}/input/input.csv",
            nanopore_run.scheduler_input_csv.encode("utf-8"),
            content_type="text/csv",
        )
        blob_service.upload_bytes(
            settings.NANOPORE_RAW_CONTAINER,
            f"{storage_prefix}/input/metadata.csv",
            nanopore_run.scheduler_metadata_csv.encode("utf-8"),
            content_type="text/csv",
        )
        # Do not publish the stopping control state here. A finalized run
        # may still have this newly published generation to process. The
        # monitor writes stopping only after every generation result has been
        # reconciled and no uploaded files remain unclaimed.
        if publish_only:
            processing_batch.status = "published"
            processing_batch.submitted_at = (
                processing_batch.submitted_at or django_timezone.now()
            )
            processing_batch.save(update_fields=["status", "submitted_at"])
            logger.info(
                "Published Nanopore manifest run=%s generation=%s blob=%s",
                sequencing_run.pk,
                processing_batch.generation,
                manifest_blob_name,
            )
            return
        mount_root = (
            f"$AZ_BATCH_NODE_MOUNTS_DIR/{settings.NANOPORE_RAW_CONTAINER}"
        )
        command = build_nanopore_command(
            settings.NANOPORE_BATCH_COMMAND,
            run_id=sequencing_run.pk,
            run_name=sequencing_run.run_name,
            manifest_blob=manifest_blob_name,
            input_container=settings.NANOPORE_RAW_CONTAINER,
            output_container=settings.NANOPORE_RESULTS_CONTAINER,
            source_root="$AZ_BATCH_TASK_WORKING_DIR/source",
            task_root="$AZ_BATCH_TASK_WORKING_DIR",
            manifest_prefix=manifest_prefix,
            control_blob=control_blob_name,
        )
        command = (
            f"export PATH={settings.NANOPORE_BATCH_RUNTIME_PATH}:$PATH; "
            f"{command}"
        )
        request_data = {
            "container": settings.NANOPORE_RAW_CONTAINER,
            "command_file": command,
            "vm_size": settings.NANOPORE_BATCH_VM_SIZE,
            "input_file_pattern": [
                f"{settings.NANOPORE_RAW_CONTAINER}/{manifest_blob_name}",
                f"{settings.NANOPORE_RAW_CONTAINER}/{storage_prefix}/input/pod5/*",
                f"{settings.NANOPORE_RAW_CONTAINER}/{storage_prefix}/input/input.csv",
                f"{settings.NANOPORE_RAW_CONTAINER}/{storage_prefix}/input/metadata.csv",
            ],
            "download_file_pattern": [],
            "output_file_pattern": ["output/"],
            "output_container": settings.NANOPORE_RESULTS_CONTAINER,
            "output_prefix": f"runs/{sequencing_run.run_name}",
            "analysis_type": "Nanopore",
            "unique_id": f"foodport-nanopore-{sequencing_run.pk}",
            "log_prefix": f"runs/{sequencing_run.run_name}/logs",
        }
        transfer_url_ttl = getattr(
            settings,
            "NANOPORE_BATCH_TRANSFER_URL_TTL_SECONDS",
            604800,
        )
        blob_service.ensure_container(settings.NANOPORE_RESULTS_CONTAINER)
        environment_variables = {
            "FOODPORT_INPUT_SAS_URL": blob_service.create_transfer_url(
                settings.NANOPORE_RAW_CONTAINER,
                "read",
                expires_in_seconds=transfer_url_ttl,
            ),
            "FOODPORT_OUTPUT_SAS_URL": blob_service.create_transfer_url(
                settings.NANOPORE_RESULTS_CONTAINER,
                "write",
                expires_in_seconds=transfer_url_ttl,
            ),
        }
        response_data = generic_api_submit(
            command=command,
            container_name=settings.NANOPORE_RAW_CONTAINER,
            vm_size=settings.NANOPORE_BATCH_VM_SIZE,
            analysis_type="Nanopore",
            input_file_pattern=request_data["input_file_pattern"],
            unique_id=request_data["unique_id"],
            download_file_pattern=request_data["download_file_pattern"],
            output_file_pattern=request_data["output_file_pattern"],
            output_container=request_data["output_container"],
            output_prefix=request_data["output_prefix"],
            log_prefix=request_data["log_prefix"],
            environment_variables=environment_variables,
        )
        submission_status = (
            str(response_data.get("status", "")).strip().lower()
        )
        if submission_status not in ("success", "submitted"):
            raise RuntimeError(
                "Batch service submission failed: "
                f"{response_data.get('error', 'Unknown Batch service error')}"
            )
        job_id = response_data["job_id"]
        task_ids = response_data.get("tasks", [])
        if not task_ids:
            raise ValueError("Batch service returned no task ID.")
    except Exception as exc:
        response_data = locals().get("response_data", {})
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                error_data = response.json()
            except ValueError:
                error_data = {}
            response_data = error_data if isinstance(error_data, dict) else {}
        retryable = (
            "Retryable Batch capacity error" in str(exc)
            or response_data.get("retryable") is True
            or (
                response is not None
                and _batch_submission_is_retryable(response, response_data)
            )
        )
        if retryable and self.request.retries < self.max_retries:
            retry_number = self.request.retries + 1
            processing_batch.status = "submitting"
            processing_batch.error = (
                "Azure GPU capacity is temporarily unavailable. "
                f"Retrying submission (attempt {retry_number} of {self.max_retries})."
            )
            processing_batch.save(update_fields=["status", "error"])
            sequencing_run.task_retry_count = retry_number
            sequencing_run.save(update_fields=["task_retry_count"])
            logger.warning(
                "Nanopore run %s hit transient Azure capacity on attempt "
                "%s/%s; retrying",
                sequencing_run.pk,
                retry_number,
                self.max_retries,
                exc_info=True,
            )
            raise self.retry(
                exc=exc,
                countdown=min(
                    NANOPORE_SUBMISSION_MAX_RETRY_DELAY,
                    NANOPORE_SUBMISSION_RETRY_DELAY
                    * (2**self.request.retries),
                ),
            )
        processing_batch.status = "failed"
        if retryable:
            processing_batch.error = f"Azure GPU capacity remained unavailable after {self.max_retries} retries."
        else:
            processing_batch.error = str(exc)[:1000]
        processing_batch.save(update_fields=["status", "error"])
        sequencing_run.workflow_state = "error"
        sequencing_run.save(update_fields=["workflow_state"])
        sequencing_run.nanopore_run.status = "error"
        sequencing_run.nanopore_run.save(update_fields=["status"])
        return

    processing_batch.status = "submitted"
    processing_batch.azure_pool_id = str(response_data.get("pool_id", ""))
    processing_batch.azure_job_id = str(job_id)
    processing_batch.azure_task_id = str(task_ids[0])
    processing_batch.submitted_at = django_timezone.now()
    processing_batch.save(
        update_fields=[
            "status",
            "azure_pool_id",
            "azure_job_id",
            "azure_task_id",
            "submitted_at",
        ]
    )
    sequencing_run.workflow_state = (
        "stopping"
        if sequencing_run.workflow_state == "stopping"
        else "processing"
    )
    sequencing_run.job_id = str(job_id)
    sequencing_run.task_id = str(task_ids[0])
    sequencing_run.batch_submit_status = response_data.get("status", "")
    sequencing_run.save(
        update_fields=[
            "workflow_state",
            "job_id",
            "task_id",
            "batch_submit_status",
        ]
    )


def build_nanopore_command(template, **paths):
    """Format the image-installed wrapper command with mounted task paths.

    Args:
        template: Wrapper command template.
        **paths: Values used to populate named template placeholders.

    Returns:
        The formatted wrapper command.
    """
    command = template.format(**paths)
    manifest_prefix = paths.get("manifest_prefix")
    if manifest_prefix and "--manifest-prefix" not in command:
        command += f' --manifest-prefix "{manifest_prefix}"'
    control_blob = paths.get("control_blob")
    if control_blob and "--control-blob" not in command:
        command += f' --control-blob "{control_blob}"'
    return command


def _batch_resource_missing(exception):
    """Return whether the Batch service reports a missing resource.

    Args:
        exception: Error raised while accessing a Batch resource.
    """
    error = getattr(exception, "error", None)
    code = getattr(error, "code", None)
    if hasattr(code, "value"):
        code = code.value
    code = str(code or "").strip().lower()

    response = getattr(exception, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is None:
        status_code = getattr(exception, "status_code", None)

    message = str(exception).lower()
    missing_codes = (
        "jobnotfound",
        "poolnotfound",
        "resourcenotfound",
        "notfound",
    )
    missing_messages = (
        "does not exist",
        "could not be found",
        "resource not found",
        "the specified job does not exist",
        "the specified pool does not exist",
    )
    return (
        status_code == 404
        or code in missing_codes
        or any(value in message for value in missing_messages)
    )


def _batch_state_value(resource):
    """Return a normalized Azure Batch resource state string.

    Args:
        resource: Resource or state value returned by the Batch service.
    """
    state = getattr(resource, "state", None)
    if hasattr(state, "value"):
        state = state.value
    state = str(state or "").strip().lower()
    if "." in state:
        state = state.rsplit(".", 1)[-1]
    return state.replace("_", "").replace("-", "")


def _append_unique_run_errors(run, errors):
    """Append cleanup errors without duplicating messages on each poll.

    Args:
        run: Sequencing run whose error list is updated.
        errors: Error messages to add to the run.
    """
    current_errors = list(run.errors or [])
    changed = False
    for error in errors:
        if error not in current_errors:
            current_errors.append(error)
            changed = True
    if changed:
        run.errors = current_errors
    return changed


def _cleanup_nanopore_batch_resources(*, batch_client, processing_batch, run):
    """Request and verify asynchronous Nanopore job and pool deletion.

    Azure Batch resource deletion is asynchronous. The job is deleted first.
    A later monitor cycle verifies that the job is absent before requesting
    pool deletion. Azure identifiers are cleared only after resource absence
    is confirmed, allowing cleanup to resume after worker restarts.

    Args:
        batch_client: Provider-neutral Batch service client.
        processing_batch: Generation whose job and pool are being removed.
        run: Sequencing run whose resource identifiers are updated.
    """
    resource_errors = []
    updated_fields = []

    job_id = processing_batch.azure_job_id
    if job_id:
        try:
            try:
                batch_client.task.list(job_id)
            except BatchServiceError as exc:
                if not _batch_resource_missing(exc):
                    raise
                job_exists = False
            else:
                job_exists = True

            if not job_exists:
                logger.info(
                    "Confirmed Nanopore Batch job deletion run=%s job=%s",
                    run.pk,
                    job_id,
                )
                processing_batch.azure_job_id = ""
                processing_batch.azure_task_id = ""
                updated_fields.extend(["azure_job_id", "azure_task_id"])
            else:
                logger.warning(
                    "Requesting Nanopore Batch job deletion run=%s job=%s",
                    run.pk,
                    job_id,
                )
                batch_client.job.delete(job_id)
        except Exception as exc:
            message = f"Nanopore job cleanup error: {exc}"
            resource_errors.append(message)
            logger.exception(
                "Could not clean up Nanopore Batch job run=%s job=%s",
                run.pk,
                job_id,
            )

        if updated_fields:
            processing_batch.save(update_fields=updated_fields)

        if resource_errors and _append_unique_run_errors(run, resource_errors):
            run.save(update_fields=["errors"])

        # The pool must not be deleted until Azure confirms job deletion.
        if processing_batch.azure_job_id:
            return {
                "complete": False,
                "pending": True,
                "errors": resource_errors,
            }

    pool_id = processing_batch.azure_pool_id
    if pool_id:
        try:
            try:
                pool = batch_client.pool.get(pool_id=pool_id)
            except BatchServiceError as exc:
                if not _batch_resource_missing(exc):
                    raise
                pool = None

            if pool is None:
                logger.info(
                    "Confirmed Nanopore Batch pool deletion run=%s pool=%s",
                    run.pk,
                    pool_id,
                )
                processing_batch.azure_pool_id = ""
                if "azure_pool_id" not in updated_fields:
                    updated_fields.append("azure_pool_id")
            else:
                pool_state = _batch_state_value(pool)
                if pool_state != "deleting":
                    logger.warning(
                        "Requesting Nanopore Batch pool deletion run=%s pool=%s",
                        run.pk,
                        pool_id,
                    )
                    batch_client.pool.delete(pool_id=pool_id)
                else:
                    logger.info(
                        "Nanopore Batch pool deletion is pending run=%s pool=%s",
                        run.pk,
                        pool_id,
                    )
        except Exception as exc:
            message = f"Nanopore pool cleanup error: {exc}"
            resource_errors.append(message)
            logger.exception(
                "Could not clean up Nanopore Batch pool run=%s pool=%s",
                run.pk,
                pool_id,
            )

    if updated_fields:
        processing_batch.save(update_fields=updated_fields)

    if resource_errors and _append_unique_run_errors(run, resource_errors):
        run.save(update_fields=["errors"])

    complete = not (
        processing_batch.azure_job_id or processing_batch.azure_pool_id
    )
    return {
        "complete": complete,
        "pending": not complete,
        "errors": resource_errors,
    }


def check_nanopore_tasks():
    """Reconcile Nanopore results, task state, and resource cleanup."""
    owner_batches = (
        NanoporeProcessingBatch.objects.filter(
            Q(azure_job_id__gt="") | Q(azure_pool_id__gt="")
        )
        .select_related("sequencing_run", "sequencing_run__nanopore_run")
        .order_by("pk")
    )
    if not owner_batches.exists():
        return

    batch_client = create_batch_client()
    result_blobs = get_storage_client()

    for owner_batch in owner_batches:
        run = owner_batch.sequencing_run
        try:
            completed_generations, failed_generations = (
                _reconcile_nanopore_generation_results(run, result_blobs)
            )
            if failed_generations:
                failed_batch = failed_generations[0]
                run.workflow_state = "error"
                run.status = "Error"
                run.failure_stage = "processing"
                run.nanopore_run.status = "error"
                run.exit_code = failed_batch.exit_code
                _append_unique_run_errors(run, [failed_batch.error])
                run.nanopore_run.save(update_fields=["status"])
                run.save(
                    update_fields=[
                        "workflow_state",
                        "status",
                        "failure_stage",
                        "exit_code",
                        "errors",
                    ]
                )
                _write_nanopore_control(run, "error")

            waiting_count = _unclaimed_nanopore_files(run).count()
            blocker = _nanopore_collection_blocker(run)
            if (
                run.workflow_state != "error"
                and not failed_generations
                and waiting_count > 0
                and blocker is None
            ):
                collect_nanopore_iteration.apply_async(
                    queue="cowbat",
                    args=(run.pk,),
                    kwargs={"force": run.workflow_state == "stopping"},
                )
            elif (
                not failed_generations
                and run.workflow_state == "stopping"
                and waiting_count == 0
                and blocker is None
            ):
                _write_nanopore_control(run, "stopping")

            # Save the terminal observation before deletion starts. Later
            # monitor cycles then bypass task polling and resume cleanup.
            if owner_batch.finished_at is None:
                try:
                    cloud_tasks = list(
                        batch_client.task.list(owner_batch.azure_job_id)
                    )
                except BatchServiceError as exc:
                    if not _batch_resource_missing(exc):
                        raise
                    owner_batch.exit_code = None
                    owner_batch.finished_at = django_timezone.now()
                    owner_batch.error = (
                        "Azure Batch job disappeared before FoodPort observed "
                        "a terminal Nanopore task state."
                    )
                    owner_batch.save(
                        update_fields=[
                            "exit_code",
                            "finished_at",
                            "error",
                        ]
                    )
                    run.workflow_state = "error"
                    run.status = "Error"
                    run.failure_stage = "cleanup"
                    run.nanopore_run.status = "error"
                    _append_unique_run_errors(run, [owner_batch.error])
                    run.nanopore_run.save(update_fields=["status"])
                    run.save(
                        update_fields=[
                            "workflow_state",
                            "status",
                            "failure_stage",
                            "errors",
                        ]
                    )
                    cloud_tasks = []

                if owner_batch.finished_at is None:
                    cloud_task = next(
                        (
                            task
                            for task in cloud_tasks
                            if str(getattr(task, "id", ""))
                            == owner_batch.azure_task_id
                        ),
                        cloud_tasks[0] if cloud_tasks else None,
                    )
                    if cloud_task is None:
                        continue
                    if _batch_state_value(cloud_task) != "completed":
                        if run.workflow_state == "error":
                            continue
                        owner_batch.status = "running"
                        owner_batch.started_at = (
                            owner_batch.started_at or django_timezone.now()
                        )
                        if run.workflow_state not in ("stopping", "error"):
                            run.workflow_state = "processing"
                        run.task_started_at = (
                            run.task_started_at or django_timezone.now()
                        )
                        owner_batch.save(
                            update_fields=["status", "started_at"]
                        )
                        run.save(
                            update_fields=[
                                "workflow_state",
                                "task_started_at",
                            ]
                        )
                        continue

                    # Read the persistent wrapper task exit code directly
                    # from Azure. owner_batch.exit_code may currently hold the
                    # scheduler exit code from the latest generation result,
                    # which must never be used as proof that the wrapper ended.
                    wrapper_exit_code = getattr(
                        getattr(cloud_task, "execution_info", None),
                        "exit_code",
                        None,
                    )
                    owner_batch.exit_code = wrapper_exit_code
                    owner_batch.finished_at = django_timezone.now()
                    run.exit_code = wrapper_exit_code
                    run.task_finished_at = owner_batch.finished_at
                    owner_batch.save(
                        update_fields=["exit_code", "finished_at"]
                    )
                    run.save(update_fields=["exit_code", "task_finished_at"])

            wrapper_exit_code = owner_batch.exit_code
            scheduler_exit_code = None
            if isinstance(owner_batch.report, dict):
                scheduler_exit_code = owner_batch.report.get(
                    "scheduler_exit_code"
                )
            # A successful wrapper cannot substitute for missing results.
            unresolved = run.nanopore_processing_batches.filter(
                last_completed_at__isnull=True,
            )

            waiting_count = _unclaimed_nanopore_files(run).count()
            blocker = _nanopore_collection_blocker(run)
            successful_drain = (
                wrapper_exit_code == 0
                and run.workflow_state != "error"
                and waiting_count == 0
                and blocker is None
                and not unresolved.exists()
                and not run.nanopore_processing_batches.filter(
                    status="failed"
                ).exists()
            )

            if not successful_drain:
                owner_batch.status = "failed"
                if not owner_batch.error:
                    owner_batch.error = (
                        f"Azure Batch wrapper task exited with code {wrapper_exit_code} "
                        "before all Nanopore generations were drained. "
                        "The latest reconciled scheduler generation exited "
                        f"with code {scheduler_exit_code}."
                    )
                    if wrapper_exit_code == 0 and unresolved.exists():
                        owner_batch.error = (
                            "Azure Batch wrapper exited without all generation "
                            "result manifests."
                        )
                run.workflow_state = "error"
                run.status = "Error"
                run.failure_stage = "processing"
                run.nanopore_run.status = "error"
                _append_unique_run_errors(run, [owner_batch.error])
                owner_batch.save(
                    update_fields=[
                        "status",
                        "last_completed_at",
                        "processed_pod5_count",
                        "error",
                    ]
                )
                run.nanopore_run.save(update_fields=["status"])
                run.save(
                    update_fields=[
                        "workflow_state",
                        "status",
                        "failure_stage",
                        "errors",
                    ]
                )

            cleanup = _cleanup_nanopore_batch_resources(
                batch_client=batch_client,
                processing_batch=owner_batch,
                run=run,
            )
            if not cleanup["complete"]:
                if successful_drain:
                    owner_batch.status = "running"
                    run.workflow_state = "stopping"
                    run.nanopore_run.status = "stopping"
                    owner_batch.save(
                        update_fields=[
                            "status",
                            "last_completed_at",
                            "processed_pod5_count",
                        ]
                    )
                    run.nanopore_run.save(update_fields=["status"])
                    run.save(update_fields=["workflow_state"])
                continue

            if successful_drain:
                owner_batch.status = "complete"
                run.workflow_state = "complete"
                run.status = "Processed"
                run.failure_stage = ""
                run.nanopore_run.status = "complete"
                run.nanopore_run.terminated_at = django_timezone.now()
                owner_batch.save(
                    update_fields=[
                        "status",
                        "last_completed_at",
                        "processed_pod5_count",
                        "azure_pool_id",
                        "azure_job_id",
                        "azure_task_id",
                    ]
                )
                run.nanopore_run.save(
                    update_fields=["status", "terminated_at"]
                )
                run.save(
                    update_fields=[
                        "workflow_state",
                        "status",
                        "failure_stage",
                    ]
                )
            else:
                owner_batch.save(
                    update_fields=[
                        "azure_pool_id",
                        "azure_job_id",
                        "azure_task_id",
                    ]
                )

        except (BatchServiceError, StorageServiceError) as exc:
            owner_batch.error = str(exc)[:1000]
            owner_batch.save(update_fields=["error"])
            message = f"Nanopore Batch polling error: {exc}"
            if _append_unique_run_errors(run, [message]):
                run.save(update_fields=["errors"])
