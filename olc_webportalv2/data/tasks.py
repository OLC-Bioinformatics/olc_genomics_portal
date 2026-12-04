"""Celery tasks for packaging raw and processed sequence data."""

import logging
import os
import re
import shutil

from celery import shared_task
from sentry_sdk import capture_exception

from olc_webportalv2.common.storage_client import get_storage_client
from olc_webportalv2.data.models import DataRequest

logger = logging.getLogger(__name__)


def _cleanup_data_request_files(data_dir: str) -> None:
    """Remove local working files for a completed or failed request."""
    for path, cleanup in (
        (data_dir, shutil.rmtree),
        (f'{data_dir}.zip', os.remove),
    ):
        try:
            cleanup(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception('Could not clean up data request path %s', path)


@shared_task
def get_assembled_data(data_request_pk: int) -> None:
    """Package processed FASTA files for a saved request.

    Args:
        data_request_pk: Primary key of the data request to process.

    """
    data_request = DataRequest.objects.get(pk=data_request_pk)
    data_dir = f'olc_webportalv2/media/data_request_{data_request_pk}'
    try:
        if not os.path.isdir(data_dir):
            os.makedirs(data_dir)
        container_name = 'processed-data'
        logger.info('Connecting to storage for request %s', data_request_pk)
        blob_client = get_storage_client()
        requested_seqids = set(data_request.seqids)
        found_seqids = set()
        for blob in blob_client.iter_objects(container_name):
            if not blob.name.endswith('.fasta'):
                continue
            seqid = blob.name[:-6]
            if seqid not in requested_seqids:
                continue
            blob_client.download_file(
                container_name,
                blob.name,
                os.path.join(data_dir, seqid + '.fasta'),
            )
            found_seqids.add(seqid)
        for seqid in data_request.seqids:
            if seqid not in found_seqids:
                data_request.missing_seqids.append(seqid)
        logger.info('Creating FASTA archive for request %s', data_request_pk)
        shutil.make_archive(data_dir, 'zip', data_dir)
        logger.info('Uploading FASTA archive for request %s', data_request_pk)
        data_request_container = f'data-request-{data_request_pk}'
        blob_client.ensure_container(data_request_container)
        blob_name = os.path.split(data_dir + '.zip')[1]
        blob_client.upload_file(
            data_request_container, blob_name, data_dir + '.zip'
        )
        sas_url = blob_client.create_transfer_url(
            data_request_container,
            'download',
            name=blob_name,
            expires_in_seconds=8 * 24 * 60 * 60,
        )
        data_request.download_link = sas_url

        if len(data_request.missing_seqids) == 0:
            data_request.status = 'Complete'
        else:
            data_request.status = 'Warning'
        data_request.save()
    except Exception as e:
        capture_exception(e)
        logger.exception('Failed to process FASTA request %s', data_request_pk)
        data_request.status = 'Error'
        data_request.save(update_fields=['status'])
    finally:
        logger.info('Cleaning up files for request %s', data_request_pk)
        _cleanup_data_request_files(data_dir)


@shared_task
def get_raw_data(data_request_pk: int) -> None:
    """Package raw FASTQ files for a saved request.

    Args:
        data_request_pk: Primary key of the data request to process.

    """
    data_request = DataRequest.objects.get(pk=data_request_pk)
    data_dir = f'olc_webportalv2/media/data_request_{data_request_pk}'
    try:
        logger.info('Processing FASTQ request %s', data_request_pk)
        if not os.path.isdir(data_dir):
            os.makedirs(data_dir)
        blob_client = get_storage_client()
        containers = blob_client.list_containers()
        requested_seqids = set(data_request.seqids)
        found_seqids = set()
        file_hits = set()
        missing_seqids = []
        for container in containers:
            if (
                re.match(r'\d{6}-[a-z0-9]', container.name)
                and '-output' not in container.name
            ):
                for blob_file in blob_client.iter_objects(container.name):
                    match = re.search(
                        r'(\d{4}-[A-Z0-9]{3,5}-\d{4}).+\.fastq\.gz$',
                        blob_file.name,
                    )
                    if match:
                        base_seqid = match.group(1)
                        if base_seqid in requested_seqids:
                            found_seqids.add(base_seqid)
                            if blob_file.name not in file_hits:
                                file_hits.add(blob_file.name)
                                blob_client.download_file(
                                    container.name,
                                    blob_file.name,
                                    os.path.join(data_dir, blob_file.name),
                                )
        for seqid in data_request.seqids:
            if seqid not in found_seqids:
                missing_seqids.append(seqid)
        logger.info('Creating FASTQ archive for request %s', data_request_pk)
        shutil.make_archive(data_dir, 'zip', data_dir)
        logger.info('Uploading FASTQ archive for request %s', data_request_pk)
        data_request_container = f'data-request-{data_request_pk}'
        blob_client.ensure_container(data_request_container)
        blob_name = os.path.split(data_dir + '.zip')[1]
        blob_client.upload_file(
            data_request_container, blob_name, data_dir + '.zip'
        )
        sas_url = blob_client.create_transfer_url(
            data_request_container,
            'download',
            name=blob_name,
            expires_in_seconds=8 * 24 * 60 * 60,
        )
        data_request.download_link = sas_url

        data_request.missing_seqids = missing_seqids
        if not missing_seqids:
            data_request.status = 'Complete'
        else:
            data_request.status = 'Warning'
        data_request.save()
    except Exception as e:
        capture_exception(e)
        logger.exception('Failed to process FASTQ request %s', data_request_pk)
        data_request.status = 'Error'
        data_request.save(update_fields=['status'])
    finally:
        logger.info('Cleaning up files for request %s', data_request_pk)
        _cleanup_data_request_files(data_dir)
