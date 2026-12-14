"""Tests for FileZone forms, storage helpers, archives, and tags."""

import base64
import hashlib
import json
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from django.test import (
    RequestFactory,
    SimpleTestCase,
    TestCase,
    override_settings,
)
from django.utils import timezone

from olc_webportalv2.common.storage_client import StorageServiceError
from olc_webportalv2.filezone.forms import (
    ContainerCreateForm,
    FileLocateForm,
    validate_container_name,
)
from olc_webportalv2.filezone.methods import (
    FileLocate,
    calculate_checksum,
    copy_blobs,
    format_blob_date,
    generate_sas,
)
from olc_webportalv2.filezone.models import Regexes
from olc_webportalv2.filezone.tasks import (
    archive,
    archive_multiple_containers,
    calculate_md5_parallel,
    list_blobs,
    locate_files,
    prep_delete_blob,
    purge_expired_searches,
    rename_blob,
    sanitise_rename,
    write_ajax,
)
from olc_webportalv2.filezone.templatetags.filezone_tags import (
    render_blob_hierarchy,
)
from olc_webportalv2.filezone.views import container_view


class FileZoneStorageTests(SimpleTestCase):
    """Verify FileZone storage-client interactions."""

    def test_format_blob_date_accepts_storage_service_timestamp(self):
        """Format the ISO-8601 timestamp returned by the Storage service."""
        self.assertEqual(
            format_blob_date('2026-11-18T15:55:13+00:00'),
            '2026/11/18, 15:55:13',
        )

    @patch('olc_webportalv2.filezone.methods.get_storage_client')
    def test_generate_sas_uses_attachment_transfer_url(self, get_client):
        """Create a week-long download link with an attachment filename."""
        client = get_client.return_value
        client.create_transfer_url.return_value = 'download-url'

        result = generate_sas('folder/result.zip', 'run-1')

        self.assertEqual(result, 'download-url')
        client.create_transfer_url.assert_called_once_with(
            'run-1',
            'read',
            name='folder/result.zip',
            expires_in_seconds=7 * 24 * 60 * 60,
            content_disposition='attachment; filename="result.zip"',
        )

    @patch('olc_webportalv2.filezone.methods.get_storage_client')
    def test_copy_blobs_uses_storage_copy_contract(self, get_client):
        """Create the destination and preserve each source object path."""
        client = get_client.return_value

        copy_blobs(
            [
                {
                    'container_name': 'source-1',
                    'blob_name': 'reports/result.zip',
                },
                {
                    'container_name': 'source-2',
                    'blob_name': 'data/sequence.fasta',
                },
            ],
            'destination',
        )

        client.ensure_container.assert_called_once_with('destination')
        self.assertEqual(
            client.copy_object.call_args_list,
            [
                call(
                    'source-1',
                    'reports/result.zip',
                    'destination',
                    'reports/result.zip',
                ),
                call(
                    'source-2',
                    'data/sequence.fasta',
                    'destination',
                    'data/sequence.fasta',
                ),
            ],
        )

    def test_checksum_streams_file_and_resets_its_position(self):
        """Calculate an upload checksum without retaining the file contents."""
        file_obj = BytesIO(b'file contents')

        result = calculate_checksum(file_obj)

        expected = base64.b64encode(
            hashlib.md5(b'file contents').digest()
        ).decode()
        self.assertEqual(result, expected)
        self.assertEqual(file_obj.tell(), 0)

    def test_blob_checksum_downloads_to_a_temporary_file(self):
        """Calculate a blob checksum using streamed storage downloads."""
        storage = Mock()
        storage.download_file.side_effect = lambda container, name, path: Path(
            path
        ).write_bytes(b'large blob')
        blob = Mock()
        blob.name = 'result.fasta'

        result = FileLocate.calculate_md5(storage, blob, 'run-1')

        self.assertEqual(
            result,
            hashlib.md5(b'large blob').hexdigest(),
        )
        storage.download_file.assert_called_once()

    @patch(
        'olc_webportalv2.filezone.methods.generate_sas',
        return_value='download-url',
    )
    @patch.object(FileLocate, 'calculate_md5', return_value='checksum')
    def test_file_search_calculates_missing_checksum(
        self,
        calculate_md5,
        generate_sas,
    ):
        """Use the storage container name when a search checksum is absent."""
        storage = Mock()
        blob = SimpleNamespace(
            name='results/sample.fasta',
            size=10,
            last_modified='2026-11-18T15:55:13+00:00',
            content_md5=None,
        )
        storage.iter_objects.return_value = iter([blob])
        container = SimpleNamespace(name='run-1')

        files, ajax = FileLocate.locate_file(
            blob_client=storage,
            containers=[container],
            expressions=['*.fasta'],
            negative_expressions=[''],
            debug=False,
        )

        calculate_md5.assert_called_once_with(
            blob_client=storage,
            blob_file=blob,
            container_name='run-1',
        )
        generate_sas.assert_called_once_with(
            blob_name='results/sample.fasta',
            container_name='run-1',
        )
        self.assertEqual(files['run-1'][0]['blob_md5'], 'checksum')
        self.assertEqual(ajax['data'][0]['blob_md5'], 'checksum')


class FileZoneFormTests(SimpleTestCase):
    """Cover invalid and boundary inputs in FileZone forms."""

    def test_missing_container_name_reports_form_error(self):
        """Keep a missing required field as a form error."""
        form = ContainerCreateForm(data={})

        self.assertFalse(form.is_valid())
        self.assertIn('container_name', form.errors)

    def test_container_name_with_no_valid_characters_returns_errors(self):
        """Reject punctuation-only names without raising SystemExit."""
        sanitized_name, errors = validate_container_name('!!!')

        self.assertEqual(sanitized_name, '')
        self.assertTrue(errors)

    def test_overlong_container_name_suggests_63_characters(self):
        """Suggest the maximum supported Azure container-name length."""
        sanitized_name, errors = validate_container_name('a' * 64)

        self.assertEqual(len(sanitized_name), 63)
        self.assertTrue(errors)

    @patch('olc_webportalv2.filezone.forms.find_containers', return_value=[])
    def test_valid_container_name_is_checked_for_uniqueness(
        self,
        find_containers,
    ):
        """Check storage uniqueness before accepting a valid name."""
        form = ContainerCreateForm(data={'container_name': 'my-container'})

        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(
            form.cleaned_data['container_name'],
            'my-container',
        )
        find_containers.assert_called_once_with()

    def test_container_name_suggests_normalized_alternative(self):
        """Suggest lowercase names with underscores converted to dashes."""
        sanitized_name, errors = validate_container_name('My_container')

        self.assertEqual(sanitized_name, 'my-container')
        self.assertTrue(errors)

    @patch(
        'olc_webportalv2.filezone.forms.find_containers',
        side_effect=StorageServiceError(None, 'offline'),
    )
    def test_storage_failure_is_reported_as_form_error(self, find_containers):
        """Report storage outages while checking container uniqueness."""
        form = ContainerCreateForm(data={'container_name': 'valid-container'})

        self.assertFalse(form.is_valid())
        self.assertIn('container_name', form.errors)
        self.assertIn('Unable to verify', form.errors['container_name'][0])
        find_containers.assert_called_once_with()

    def test_missing_file_pattern_reports_field_error(self):
        """Require a file search pattern without indexing missing data."""
        form = FileLocateForm(data={})

        self.assertFalse(form.is_valid())
        self.assertIn('file_regex', form.errors)


class FileZoneTemplateTagTests(SimpleTestCase):
    """Verify storage-derived values are escaped in generated table rows."""

    def test_blob_names_are_escaped_before_rendering(self):
        """Treat blob names as text rather than executable markup."""
        blob_name = '<script>alert(1)</script>.fasta'
        rendered = render_blob_hierarchy(
            {
                blob_name: {
                    'pk': 1,
                    'blob_name': blob_name,
                    'blob_size': '1 KB',
                    'blob_date': '2026/01/01',
                    'blob_md5': 'checksum',
                    'blob_download_link': 'https://storage.example/download',
                }
            }
        )

        self.assertIn('&lt;script&gt;', rendered)
        self.assertNotIn('<script>', rendered)

    def test_selection_checkboxes_have_names_for_files_and_folders(self):
        """Give screen-reader users context for each selectable blob row."""
        rendered = render_blob_hierarchy(
            {
                'reports': {
                    '__type__': 'folder',
                    'contents': {
                        'report.csv': {
                            'pk': 1,
                            'blob_name': 'report.csv',
                            'blob_size': '1 KB',
                            'blob_date': '2026/01/01',
                            'blob_md5': 'checksum',
                            'blob_download_link': (
                                'https://storage.example/download'
                            ),
                        }
                    },
                }
            }
        )

        self.assertIn('aria-label="Select folder reports"', rendered)
        self.assertIn('aria-label="Select file report.csv"', rendered)


class FileZoneArchiveTests(SimpleTestCase):
    """Verify selected blobs retain unique and safe archive paths."""

    @patch('olc_webportalv2.filezone.tasks.generate_archive_download_link')
    def test_archive_preserves_paths_across_containers(self, generate_link):
        """Avoid overwriting same-named files from different containers."""
        storage = Mock()
        storage.download_file.side_effect = lambda container, name, path: Path(
            path
        ).write_bytes(f'{container}/{name}'.encode())
        archived_names = []

        def capture_archive(
            blob_service_client,
            container_name,
            output_zipfile,
        ):
            with ZipFile(output_zipfile) as archive_file:
                archived_names.extend(archive_file.namelist())
            return 'download-url'

        generate_link.side_effect = capture_archive
        result = archive_multiple_containers(
            blob_client=storage,
            blob_list=[
                {
                    'container_name': 'first',
                    'blob_name': 'runs/result.txt',
                },
                {
                    'container_name': 'second',
                    'blob_name': 'runs/result.txt',
                },
                {
                    'container_name': 'third',
                    'blob_name': '../../etc/passwd',
                },
            ],
            filezone_pk=7,
        )

        self.assertEqual(result, 'download-url')
        self.assertEqual(
            archived_names,
            [
                'first/runs/result.txt',
                'second/runs/result.txt',
                'third/etc/passwd',
            ],
        )


class FileZoneTaskTests(SimpleTestCase):
    """Verify task behavior for incomplete search requests."""

    @patch('olc_webportalv2.filezone.tasks.generate_sas', return_value='url')
    @patch('olc_webportalv2.filezone.tasks.format_blob_date', return_value='date')
    @patch('olc_webportalv2.filezone.tasks.human_bytes', return_value='size')
    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    @patch('olc_webportalv2.filezone.tasks.ContainerName.objects.get')
    def test_list_blobs_skips_empty_objects_and_builds_hierarchy(
        self,
        get_container,
        get_client,
        human_bytes,
        format_blob_date_mock,
        generate_sas_mock,
    ):
        """Return non-empty objects with calculated metadata in path order."""
        get_container.return_value.container_name = 'run-1'
        get_client.return_value.list_objects.return_value = [
            SimpleNamespace(
                name='nested/a.txt',
                size=10,
                last_modified='timestamp',
                content_md5=base64.b64encode(b'a-md5').decode(),
            ),
            SimpleNamespace(
                name='empty.txt',
                size=0,
                last_modified='timestamp',
                content_md5=None,
            ),
            SimpleNamespace(
                name='b.txt',
                size=20,
                last_modified='timestamp',
                content_md5=base64.b64encode(b'b-md5').decode(),
            ),
        ]

        hierarchy, pk_to_blob = list_blobs(filezone_pk=9)

        self.assertEqual(list(pk_to_blob), [1, 2])
        self.assertEqual(pk_to_blob[1]['blob_full_path'], 'b.txt')
        self.assertEqual(
            hierarchy['nested']['contents']['a.txt']['blob_md5'],
            '612d6d6435',
        )
        self.assertNotIn('empty.txt', pk_to_blob[1]['blob_name'])
        self.assertEqual(human_bytes.call_count, 2)
        self.assertEqual(format_blob_date_mock.call_count, 2)
        self.assertEqual(generate_sas_mock.call_count, 2)

    @patch.object(FileLocate, 'calculate_md5', return_value='fallback-md5')
    def test_md5_calculation_falls_back_when_storage_has_no_checksum(
        self, calculate_md5
    ):
        blob = SimpleNamespace(name='result.txt', content_md5=None)
        storage = Mock()

        result = calculate_md5_parallel(storage, blob, 'run-1')

        self.assertEqual(result, 'fallback-md5')
        calculate_md5.assert_called_once_with(
            blob_client=storage,
            blob_file=blob,
            container_name='run-1',
        )

    def test_rename_rejects_storage_special_characters(self):
        self.assertEqual(sanitise_rename('new/name#.txt'), {'#'})

    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    def test_rename_copies_then_deletes_the_original(self, get_client):
        storage = get_client.return_value

        errors = rename_blob('old.txt', 'new.txt', 'run-1')

        self.assertEqual(errors, [])
        storage.copy_object.assert_called_once_with(
            'run-1', 'old.txt', 'run-1', 'new.txt'
        )
        storage.delete_object.assert_called_once_with('run-1', 'old.txt')

    def test_delete_helper_reports_each_failed_blob(self):
        storage = Mock()
        storage.delete_object.side_effect = [
            None,
            StorageServiceError(None, 'permission denied'),
        ]

        errors, failed_paths = prep_delete_blob(
            storage,
            [
                {'blob_full_path': 'first.txt'},
                {'blob_full_path': 'second.txt'},
            ],
            'run-1',
        )

        self.assertEqual(len(errors), 1)
        self.assertEqual(failed_paths, ['second.txt'])

    @patch('olc_webportalv2.filezone.tasks.generate_archive_download_link')
    def test_single_container_archive_keeps_relative_blob_paths(self, link):
        storage = Mock()
        storage.download_file.side_effect = lambda container, name, path: (
            Path(path).write_bytes(f'{container}/{name}'.encode())
        )
        link.return_value = 'archive-url'
        archived_names = []

        def capture_archive(
            blob_service_client,
            container_name,
            output_zipfile,
        ):
            with ZipFile(output_zipfile) as archive_file:
                archived_names.extend(archive_file.namelist())
            return 'archive-url'

        link.side_effect = capture_archive
        result = archive(
            storage,
            [{'blob_full_path': 'nested/result.txt'}],
            'run-1',
            12,
        )

        self.assertEqual(result, 'archive-url')
        self.assertEqual(archived_names, ['nested/result.txt'])

    @patch('olc_webportalv2.filezone.tasks.Regexes.objects.get')
    def test_locate_files_rejects_missing_file_patterns(self, get_request):
        """Fail a malformed search instead of matching every stored blob."""
        request = Mock(file_regex_list=None)
        get_request.return_value = request

        with self.assertRaisesRegex(ValueError, 'no file search patterns'):
            locate_files.run(filezone_pk=17)

        self.assertEqual(request.status, 'Failed')
        request.save.assert_called_once_with(update_fields=['status'])


class FileZoneStaleSearchCleanupTests(TestCase):
    """Verify expired FileZone searches and generated results are removed."""

    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    def test_purges_all_statuses_at_or_before_the_seven_day_cutoff(
        self,
        get_storage,
    ):
        storage = Mock()
        get_storage.return_value = storage
        cutoff = timezone.localdate() - timedelta(days=7)
        expired = [
            Regexes.objects.create(status=status)
            for status in ('Processing', 'Complete', 'Error', 'Unprocessed')
        ]
        recent = Regexes.objects.create(status='Complete')
        expired_ids = [request.pk for request in expired]
        Regexes.objects.filter(pk__in=expired_ids).update(created_at=cutoff)

        with TemporaryDirectory() as temp_dir:
            static_root = Path(temp_dir) / 'staticfiles'
            with override_settings(
                ROOT_DIR=temp_dir,
                STATIC_ROOT=str(static_root),
            ):
                runtime_directory = (
                    Path(temp_dir)
                    / 'olc_webportalv2'
                    / 'static'
                    / 'ajax'
                    / 'filezone'
                    / str(expired[1].pk)
                )
                collected_directory = (
                    static_root / 'ajax' / 'filezone' / str(expired[1].pk)
                )
                runtime_directory.mkdir(parents=True)
                collected_directory.mkdir(parents=True)
                (runtime_directory / 'arrays.txt').write_text('{}')
                (collected_directory / 'arrays.txt').write_text('{}')

                deleted = purge_expired_searches.run()

                self.assertFalse(runtime_directory.exists())
                self.assertFalse(collected_directory.exists())

        self.assertEqual(deleted, len(expired))
        self.assertEqual(
            Regexes.objects.filter(pk__in=expired_ids).count(),
            0,
        )
        self.assertTrue(Regexes.objects.filter(pk=recent.pk).exists())
        self.assertEqual(storage.delete_object.call_count, len(expired))
        storage.delete_object.assert_has_calls(
            [
                call(
                    'filezone-archives',
                    f'filezone_request_{filezone_pk}.zip',
                )
                for filezone_pk in expired_ids
            ],
            any_order=True,
        )
        self.assertEqual(purge_expired_searches.run(), 0)

    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    def test_retains_record_when_generated_results_cannot_be_removed(
        self,
        get_storage,
    ):
        cutoff = timezone.localdate() - timedelta(days=7)
        request = Regexes.objects.create(status='Complete')
        Regexes.objects.filter(pk=request.pk).update(created_at=cutoff)

        with TemporaryDirectory() as temp_dir:
            with override_settings(
                ROOT_DIR=temp_dir,
                STATIC_ROOT=str(Path(temp_dir) / 'staticfiles'),
            ):
                results_directory = (
                    Path(temp_dir)
                    / 'olc_webportalv2'
                    / 'static'
                    / 'ajax'
                    / 'filezone'
                    / str(request.pk)
                )
                results_directory.mkdir(parents=True)
                with patch(
                    'olc_webportalv2.filezone.tasks.shutil.rmtree',
                    side_effect=PermissionError('permission denied'),
                ):
                    with self.assertLogs(
                        'olc_webportalv2.filezone.tasks',
                        level='ERROR',
                    ):
                        deleted = purge_expired_searches.run()

                self.assertEqual(deleted, 0)
                self.assertTrue(results_directory.exists())
                self.assertTrue(
                    Regexes.objects.filter(pk=request.pk).exists()
                )

    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    def test_missing_archive_is_not_a_purge_failure(self, get_storage):
        storage = Mock()
        storage.delete_object.side_effect = StorageServiceError(
            404,
            'archive not found',
        )
        get_storage.return_value = storage
        request = Regexes.objects.create(status='Complete')
        Regexes.objects.filter(pk=request.pk).update(
            created_at=timezone.localdate() - timedelta(days=7)
        )

        self.assertEqual(purge_expired_searches.run(), 1)
        self.assertFalse(Regexes.objects.filter(pk=request.pk).exists())
        storage.delete_object.assert_called_once_with(
            'filezone-archives',
            f'filezone_request_{request.pk}.zip',
        )

    @patch('olc_webportalv2.filezone.tasks.get_storage_client')
    def test_retains_record_when_archive_cleanup_fails(self, get_storage):
        storage = Mock()
        storage.delete_object.side_effect = StorageServiceError(
            503,
            'storage unavailable',
        )
        get_storage.return_value = storage
        request = Regexes.objects.create(status='Complete')
        Regexes.objects.filter(pk=request.pk).update(
            created_at=timezone.localdate() - timedelta(days=7)
        )

        with self.assertLogs(
            'olc_webportalv2.filezone.tasks',
            level='ERROR',
        ):
            deleted = purge_expired_searches.run()

        self.assertEqual(deleted, 0)
        self.assertTrue(Regexes.objects.filter(pk=request.pk).exists())


class FileZoneAjaxOutputTests(SimpleTestCase):
    """Verify generated AJAX results use the shared static directory."""

    def test_write_ajax_targets_static_root(self):
        with TemporaryDirectory() as temp_dir:
            root_dir = Path(temp_dir) / 'source'
            static_root = Path(temp_dir) / 'staticfiles'
            with override_settings(
                ROOT_DIR=str(root_dir),
                STATIC_ROOT=str(static_root),
            ):
                write_ajax({'data': []}, filezone_pk=17)

            output_path = (
                static_root
                / 'ajax'
                / 'filezone'
                / '17'
                / 'arrays.txt'
            )
            legacy_path = (
                root_dir
                / 'olc_webportalv2'
                / 'static'
                / 'ajax'
                / 'filezone'
                / '17'
                / 'arrays.txt'
            )
            self.assertEqual(
                json.loads(output_path.read_text(encoding='utf-8')),
                {'data': []},
            )
            self.assertFalse(legacy_path.exists())


class FileZoneViewTests(SimpleTestCase):
    """Verify storage requests made by FileZone views."""

    @patch('olc_webportalv2.filezone.views.render')
    @patch('olc_webportalv2.filezone.views.prep_delete_blob')
    @patch('olc_webportalv2.filezone.views.get_storage_client')
    @patch('olc_webportalv2.filezone.views.list_blobs')
    @patch('olc_webportalv2.filezone.views.get_object_or_404')
    def test_delete_uses_the_active_storage_client(
        self,
        get_container,
        list_container_blobs,
        get_storage,
        delete_blobs,
        render_template,
    ):
        """Pass the initialized storage client to the delete helper."""
        storage = Mock()
        container = Mock(pk=1, container_name='run-1')
        get_container.return_value = container
        get_storage.return_value = storage
        list_container_blobs.side_effect = [
            ([], {1: {'blob_full_path': 'results/file.txt'}}),
            ([], {}),
        ]
        delete_blobs.return_value = ([], [])
        render_template.return_value = 'rendered'
        request = RequestFactory().post(
            '/',
            {
                'form-action': 'delete',
                'selected_options[]': ['1'],
            },
        )
        request.user = Mock(is_authenticated=True)

        response = container_view.__wrapped__(request, filezone_pk=1)

        self.assertEqual(response, 'rendered')
        delete_blobs.assert_called_once_with(
            blob_client=storage,
            blob_list=[{'blob_full_path': 'results/file.txt'}],
            container_name='run-1',
        )
