import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory

from olc_webportalv2.primer_finder.forms import ValidatorTargetFormSetFactory
from olc_webportalv2.primer_finder.methods import (
    _download_reports,
    create_blob_from_summary,
    retrieve_panel_seqids,
)
from olc_webportalv2.primer_finder.models import (
    PrimerVerifierRequest,
    ValidatorRequest,
)
from olc_webportalv2.primer_finder.tasks import (
    _archive_reports_and_upload,
    _create_primer_cmd,
    _generate_input_blob_sas_urls,
    _generate_sas_urls,
)
from olc_webportalv2.primer_finder.validator_gene_reports import (
    filter_report_by_gene_categories,
    gene_exclusion_note,
)
from olc_webportalv2.primer_finder.views import (
    primer_validator_home,
    primer_validator_processing,
    primer_validator_results,
    primer_verifier_home,
    primer_verifier_processing,
    primer_verifier_results,
)


class ValidatorHistoryViewTests(unittest.TestCase):
    @patch('olc_webportalv2.primer_finder.views.render')
    @patch(
        'olc_webportalv2.primer_finder.views.ValidatorRequest.objects.filter'
    )
    def test_home_lists_validator_requests(self, filter_requests, render):
        user = SimpleNamespace(is_authenticated=True)
        request = RequestFactory().get('/primer_finder/primer_validator/')
        request.user = user
        projects = [SimpleNamespace(pk=377)]
        filtered_projects = Mock()
        ordered_projects = Mock()
        filtered_projects.only.return_value = ordered_projects
        ordered_projects.order_by.return_value = projects
        filter_requests.return_value = filtered_projects
        render.return_value = HttpResponse()

        with patch(
            'olc_webportalv2.primer_finder.views.paginate_queryset',
            return_value=projects,
        ) as paginate:
            response = primer_validator_home(request)

        self.assertEqual(response.status_code, 200)
        filter_requests.assert_called_once_with(user=user)
        filtered_projects.only.assert_called_once_with(
            'pk',
            'project_name',
            'status',
            'report_download_link',
            'created_at',
        )
        ordered_projects.order_by.assert_called_once_with(
            '-created_at', '-pk'
        )
        paginate.assert_called_once_with(projects, None)
        render.assert_called_once_with(
            request,
            'primer_finder/validator_home.html',
            {'validator_projects': projects, 'page_obj': projects},
        )

    @patch('olc_webportalv2.primer_finder.views.render')
    @patch('olc_webportalv2.primer_finder.views.get_object_or_404')
    def test_processing_passes_validator_request_to_template(
        self, get_object, render
    ):
        request = RequestFactory().get(
            '/primer_finder/primer_validator_processing/435/'
        )
        request.user = SimpleNamespace(is_authenticated=True)
        validator_request = SimpleNamespace(emails_array=[])
        get_object.return_value = validator_request
        render.return_value = HttpResponse()

        response = primer_validator_processing(request, validator_pk=435)

        self.assertEqual(response.status_code, 200)
        get_object.assert_called_once_with(
            ValidatorRequest, pk=435, user=request.user
        )
        args, kwargs = render.call_args
        self.assertEqual(
            args[:2],
            (request, 'primer_finder/validator_processing.html'),
        )
        self.assertIs(
            args[2]['primer_validator_request'],
            validator_request,
        )
        self.assertIn('form', args[2])
        self.assertFalse(kwargs)

    @patch('olc_webportalv2.primer_finder.views.render')
    @patch('olc_webportalv2.primer_finder.views.get_object_or_404')
    @patch(
        'olc_webportalv2.primer_finder.views.ValidatorPrimerSet.objects.filter'
    )
    @patch('olc_webportalv2.primer_finder.views.ValidatorPanel.objects.filter')
    def test_results_render_validator_template_and_models(
        self,
        filter_panels,
        filter_primers,
        get_object,
        render,
    ):
        request = RequestFactory().get(
            '/primer_finder/primer_validator_results/435/'
        )
        request.user = SimpleNamespace(is_authenticated=True)
        validator_request = SimpleNamespace(
            pk=435,
            summary='{}',
            gene_results=[
                {'target': 'invA', 'identity': '98.5'},
                {'target': 'invA', 'identity': '99.0'},
                {'target': 'stn', 'identity': None},
            ],
        )
        filter_panels.return_value = []
        filter_primers.return_value = []
        get_object.return_value = validator_request
        render.return_value = HttpResponse()

        response = primer_validator_results(request, validator_pk=435)

        self.assertEqual(response.status_code, 200)
        get_object.assert_called_once_with(
            ValidatorRequest, pk=435, user=request.user
        )
        filter_primers.assert_called_once_with(validator_request_id=435)
        filter_panels.assert_called_once_with(validator_request_id=435)
        args, kwargs = render.call_args
        self.assertEqual(
            args[:2],
            (request, 'primer_finder/validator_results.html'),
        )
        self.assertIs(args[2]['primer_validator_request'], validator_request)
        self.assertNotIn('sample_results', args[2])
        self.assertEqual(
            args[2]['gene_result_summary'],
            [
                {'target': 'invA', 'hit_count': 2, 'best_identity': 99.0},
                {'target': 'stn', 'hit_count': 1, 'best_identity': None},
            ],
        )
        self.assertEqual(args[2]['gene_result_count'], 3)
        self.assertFalse(kwargs)

    def test_validator_results_template_displays_gene_summary(self):
        html = render_to_string(
            'primer_finder/validator_results.html',
            {
                'primer_validator_request': SimpleNamespace(
                    project_name='gene-results',
                    gene_exclusion_note='',
                    report_download_link='https://example.test/gene-reports',
                ),
                'gene_result_summary': [
                    {
                        'target': 'CP007492.1:1216156-1216914',
                        'hit_count': 212,
                        'best_identity': 100.0,
                    },
                ],
                'gene_result_count': 212,
                'primers': [],
                'clean_primers': {},
                'mismatch_details': {},
                'panels': [],
                'genera': [],
            },
        )

        self.assertIn('Gene Search Results', html)
        self.assertIn('CP007492.1:1216156-1216914', html)
        self.assertIn('212', html)
        self.assertIn('Download full gene report archive', html)
        self.assertIn('https://example.test/gene-reports', html)


class VerifierHistoryViewTests(unittest.TestCase):
    @patch('olc_webportalv2.primer_finder.views.render')
    @patch(
        'olc_webportalv2.primer_finder.views.'
        'PrimerVerifierRequest.objects.filter'
    )
    def test_home_lists_verifier_requests(self, filter_requests, render):
        user = SimpleNamespace(is_authenticated=True)
        request = RequestFactory().get('/primer_finder/primer_verifier/')
        request.user = user
        projects = [SimpleNamespace(pk=484)]
        filtered_projects = Mock()
        ordered_projects = Mock()
        filtered_projects.only.return_value = ordered_projects
        ordered_projects.order_by.return_value = projects
        filter_requests.return_value = filtered_projects
        render.return_value = HttpResponse()

        with patch(
            'olc_webportalv2.primer_finder.views.paginate_queryset',
            return_value=projects,
        ) as paginate:
            response = primer_verifier_home(request)

        self.assertEqual(response.status_code, 200)
        filter_requests.assert_called_once_with(user=user)
        filtered_projects.only.assert_called_once_with(
            'pk',
            'project_name',
            'status',
            'report_download_link',
            'created_at',
        )
        ordered_projects.order_by.assert_called_once_with(
            '-created_at', '-pk'
        )
        paginate.assert_called_once_with(projects, None)
        render.assert_called_once_with(
            request,
            'primer_finder/verifier_home.html',
            {'verifier_projects': projects, 'page_obj': projects},
        )

    @patch('olc_webportalv2.primer_finder.views.render')
    @patch('olc_webportalv2.primer_finder.views.get_object_or_404')
    def test_processing_uses_verifier_request(self, get_object, render):
        user = SimpleNamespace(is_authenticated=True)
        request = RequestFactory().get(
            '/primer_finder/primer_verifier_processing/484/'
        )
        request.user = user
        verifier_request = SimpleNamespace(emails_array=[])
        get_object.return_value = verifier_request
        render.return_value = HttpResponse()

        response = primer_verifier_processing(request, verifier_pk=484)

        self.assertEqual(response.status_code, 200)
        get_object.assert_called_once_with(
            PrimerVerifierRequest, pk=484, user=user
        )
        args, kwargs = render.call_args
        self.assertEqual(
            args[:2],
            (
                request,
                'primer_finder/verifier_processing.html',
            ),
        )
        self.assertIs(args[2]['primer_verifier_request'], verifier_request)
        self.assertIn('form', args[2])
        self.assertFalse(kwargs)

    @patch('olc_webportalv2.primer_finder.views.VerifierPanel.objects.filter')
    @patch(
        'olc_webportalv2.primer_finder.views.VerifierPrimerSet.objects.filter'
    )
    @patch('olc_webportalv2.primer_finder.views.get_object_or_404')
    @patch('olc_webportalv2.primer_finder.views.render')
    def test_results_use_verifier_child_models(
        self, render, get_object, filter_primers, filter_panels
    ):
        user = SimpleNamespace(is_authenticated=True)
        request = RequestFactory().get(
            '/primer_finder/primer_verifier_results/484/'
        )
        request.user = user
        verifier_request = SimpleNamespace(pk=484, summary='{}')
        primer = SimpleNamespace(primer_name='primer-a')
        panel = SimpleNamespace(panel='inclusivity', genus='Example')
        get_object.return_value = verifier_request
        filter_primers.return_value = [primer]
        filter_panels.return_value = [panel]
        render.return_value = HttpResponse()

        response = primer_verifier_results(request, verifier_pk=484)

        self.assertEqual(response.status_code, 200)
        get_object.assert_called_once_with(
            PrimerVerifierRequest, pk=484, user=user
        )
        filter_primers.assert_called_once_with(verifier_request_id=484)
        filter_panels.assert_called_once_with(verifier_request_id=484)
        self.assertEqual(
            render.call_args.args[1],
            'primer_finder/verifier_results.html',
        )


class PrimerFinderStorageTests(unittest.TestCase):
    def test_versioned_panel_sequence_ids_match_their_genus(self):
        with tempfile.TemporaryDirectory() as run_folder:
            Path(run_folder, 'bds-stec-1.0.0_seqids.txt').write_text(
                'BDS-VTEC001\nBDS-VTEC002\n',
                encoding='utf-8',
            )

            result = retrieve_panel_seqids(
                genus='bds-stec',
                run_folder=run_folder,
                seq_dictionary={},
            )

        self.assertEqual(
            result,
            {'bds-stec': ['BDS-VTEC001', 'BDS-VTEC002']},
        )

    @patch('olc_webportalv2.primer_finder.methods.get_storage_client')
    def test_download_reports_handles_empty_directory_markers(self, get_client):
        client = get_client.return_value
        client.list_objects.return_value = [
            SimpleNamespace(name='reports', size=0),
            SimpleNamespace(name='reports/primer.xlsx', size=128),
            SimpleNamespace(name='reports/gene', size=0),
            SimpleNamespace(name='reports/gene/hits.tsv', size=128),
            SimpleNamespace(name='exclusivity/empty.txt', size=0),
        ]

        def download_file(container_name, blob_name, file_path):
            destination = Path(file_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b'data')

        client.download_file.side_effect = download_file

        with tempfile.TemporaryDirectory() as temp_dir:
            run_folder = os.path.join(temp_dir, 'primer-run')
            os.makedirs(run_folder)
            Path(run_folder, 'reports').touch()

            _download_reports(
                container_name='primer-run',
                run_folder=run_folder,
            )

            self.assertTrue(Path(run_folder, 'reports').is_dir())
            self.assertTrue(Path(run_folder, 'reports', 'gene').is_dir())
            self.assertEqual(
                [
                    call_args.args[1]
                    for call_args in client.download_file.call_args_list
                ],
                [
                    'reports/primer.xlsx',
                    'reports/gene/hits.tsv',
                    'exclusivity/empty.txt',
                ],
            )

    def test_report_archive_handles_empty_directory_markers(self):
        blob_client = Mock()
        blob_client.list_objects.return_value = [
            SimpleNamespace(name='reports/gene', size=0),
            SimpleNamespace(name='reports/gene/hits.tsv', size=4),
        ]
        archived_names = []

        def download_file(container_name, blob_name, file_path):
            destination = Path(file_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b'data')

        def upload_file(container_name, blob_name, file_path, content_type):
            with zipfile.ZipFile(file_path) as archive:
                archived_names.extend(archive.namelist())

        blob_client.download_file.side_effect = download_file
        blob_client.upload_file.side_effect = upload_file

        _archive_reports_and_upload(
            blob_client=blob_client,
            container_name='primer-run',
        )

        self.assertIn('reports/gene/hits.tsv', archived_names)
        blob_client.upload_file.assert_called_once()

    def test_primer_command_includes_probe_and_copies_reports(self):
        request = SimpleNamespace(
            probe_sequence='ACGT',
            mismatches=2,
            min_amplicon_size=0,
            max_amplicon_size=1500,
            range_buffer=0,
            contig_breaks=False,
        )

        command = _create_primer_cmd(
            container_name='primer-run',
            file_name='primers.fasta',
            input_blobs=[],
            path='$AZ_BATCH_NODE_MOUNTS_DIR/primer-run',
            request=request,
        )

        self.assertIn('-p /datadrive/primer-run/probe.fasta', command)
        self.assertIn(
            'cp -R /datadrive/primer-run/reports "$mount_dir/"',
            command,
        )

    @patch('olc_webportalv2.primer_finder.tasks.get_storage_client')
    def test_input_urls_are_deduplicated_and_expiring(self, get_client):
        client = get_client.return_value
        client.object_exists.return_value = True
        client.create_transfer_url.side_effect = ['first-url', 'second-url']

        result = _generate_input_blob_sas_urls(
            container_name='primer-run',
            blob_names=['panel.json', 'primers.csv', 'panel.json'],
        )

        self.assertEqual(
            result,
            [
                {'blob_name': 'panel.json', 'sas_url': 'first-url'},
                {'blob_name': 'primers.csv', 'sas_url': 'second-url'},
            ],
        )
        self.assertEqual(
            client.object_exists.call_args_list,
            [
                call('primer-run', 'panel.json'),
                call('primer-run', 'primers.csv'),
            ],
        )
        self.assertEqual(
            client.create_transfer_url.call_args_list,
            [
                call(
                    'primer-run',
                    'read',
                    name='panel.json',
                    expires_in_seconds=12 * 60 * 60,
                ),
                call(
                    'primer-run',
                    'read',
                    name='primers.csv',
                    expires_in_seconds=12 * 60 * 60,
                ),
            ],
        )

    def test_report_sas_urls_use_read_action_and_supported_expiry(self):
        blob_client = Mock()
        blob_client.create_transfer_url.side_effect = [
            'summary-url',
            'archive-url',
        ]

        result = _generate_sas_urls(
            blob_client=blob_client,
            container_name='primer-run',
        )

        self.assertEqual(result, ('summary-url', 'archive-url'))
        self.assertEqual(
            blob_client.create_transfer_url.call_args_list,
            [
                call(
                    'primer-run',
                    'read',
                    name='reports/primer-run_summary_report.xlsx',
                    expires_in_seconds=7 * 24 * 60 * 60,
                ),
                call(
                    'primer-run',
                    'read',
                    name='primer-run_reports.zip',
                    expires_in_seconds=7 * 24 * 60 * 60,
                ),
            ],
        )

    @patch('olc_webportalv2.primer_finder.tasks.get_storage_client')
    def test_input_url_generation_rejects_missing_blob(self, get_client):
        client = get_client.return_value
        client.object_exists.return_value = False

        with self.assertRaisesRegex(
            FileNotFoundError, 'primer-run/missing.json'
        ):
            _generate_input_blob_sas_urls(
                container_name='primer-run',
                blob_names=['missing.json'],
            )

        client.create_transfer_url.assert_not_called()

    @patch('olc_webportalv2.primer_finder.methods.get_storage_client')
    def test_summary_is_uploaded_through_storage_client(self, get_client):
        request = SimpleNamespace(
            container_namer=Mock(return_value='primer-run'),
            summary='{"status": "complete"}',
        )

        create_blob_from_summary(request=request)

        get_client.return_value.upload_bytes.assert_called_once_with(
            'primer-run',
            'reports/primer-run_summary_report.json',
            b'{"status": "complete"}',
        )


class ValidatorGeneReportTests(unittest.TestCase):
    def test_selected_gene_categories_filter_summary_strains(self):
        report = {
            'target': {
                'inclusivity': {
                    'strain-with-frame-shift': {'amplicon_length': 100},
                    'strain-retained': {'amplicon_length': 120},
                }
            }
        }

        filtered = filter_report_by_gene_categories(
            json.dumps(report),
            {'strain-with-frame-shift': ['FRAME_SHIFT']},
            {'FRAME_SHIFT'},
        )

        self.assertEqual(
            json.loads(filtered),
            {
                'target': {
                    'inclusivity': {
                        'strain-retained': {'amplicon_length': 120},
                    }
                }
            },
        )

    def test_exclusion_note_only_mentions_applied_exclusions(self):
        self.assertEqual(
            gene_exclusion_note(
                {'FRAME_SHIFT'},
                {'strain-a': ['FRAME_SHIFT'], 'strain-b': ['EXTENDED']},
            ),
            'Gene-analysis exclusions: FRAME_SHIFT category selected; '
            '1 strain removed from summary totals and model results. '
            'Categorized strains remain in the Excel report.',
        )
        self.assertEqual(
            gene_exclusion_note({'FRAME_SHIFT'}, {}),
            '',
        )

    def test_salmonella_rule_requires_marker_per_sample(self):
        data = {
            'targets-TOTAL_FORMS': '2',
            'targets-INITIAL_FORMS': '0',
            'targets-MIN_NUM_FORMS': '1',
            'targets-MAX_NUM_FORMS': '1000',
        }
        for index, (sample, target) in enumerate(
            (
                ('sample-a', 'invA'),
                ('sample-b', 'other'),
            )
        ):
            data.update(
                {
                    f'targets-{index}-sample_name': sample,
                    f'targets-{index}-target_name': target,
                    f'targets-{index}-forward_primer': 'ACGTACGT',
                    f'targets-{index}-reverse_primer': 'TGCATGCA',
                    f'targets-{index}-probe_sequence': '',
                    f'targets-{index}-probe_'
                    'evaluation_method': 'percent_identity',
                    f'targets-{index}-probe_percent_identity': '80',
                    f'targets-{index}-probe_max_differences': '2',
                    f'targets-{index}-gene_sequence': '',
                }
            )
        formset = ValidatorTargetFormSetFactory(data, prefix='targets')
        formset.classification_rule = 'salmonella'
        formset.logic = ''

        self.assertFalse(formset.is_valid())
        self.assertIn(
            'Each Salmonella sample requires an invA or stn target.',
            str(formset.non_form_errors()),
        )
