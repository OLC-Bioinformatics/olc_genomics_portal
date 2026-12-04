from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from olc_webportalv2.cowbat.models import SequencingRun
from olc_webportalv2.users.models import User


class SampleTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User.objects.create(username="TestUser")
        user.set_password("password")
        user.save()
        SequencingRun.objects.create(
            run_name="181213_TEST",
            seqids=["2222-SEQ-0001", "2222-SEQ-0002"],
            realtime_strains={
                "2222-SEQ-0001": "False",
                "2222-SEQ-0002": "True",
            },
        )
        SequencingRun.objects.create(run_name="123456_TEST")

    # Views to test: processing, assembly home, metadata/interop/sequence
    # uploads, and retrying sequence-data uploads.
    def test_assembly_home_login_required(self):
        resp = self.client.get(reverse("cowbat:assembly_home"))
        self.assertEqual(
            resp.status_code, 302
        )  # Should get 302 redirected if user is not logged in.

    # Verifying that all the run names are in the table
    def test_assembly_home(self):
        self.client.login(username="TestUser", password="password")
        resp = self.client.get(reverse("cowbat:assembly_home"))
        self.assertEqual(resp.status_code, 200)
        sequencing_runs = list(resp.context["sequencing_runs"])
        for run in sequencing_runs:
            self.assertIn(run.run_name, resp.content.decode("utf-8"))
            self.assertTrue(
                {"sample_plate", "realtime_strains"}.issubset(
                    run.get_deferred_fields()
                )
            )

    def test_assembly_home_lists_merge_runs_after_descending_regular_runs(self):
        self.client.login(username="TestUser", password="password")
        expected_order = [
            "999999-sequencing",
            "100000-sequencing",
            "999999-merge",
            "100000-merge",
        ]
        for run_name in expected_order:
            SequencingRun.objects.create(run_name=run_name)

        response = self.client.get(reverse("cowbat:assembly_home"))

        self.assertEqual(response.status_code, 200)
        displayed_names = [
            run.run_name for run in response.context["sequencing_runs"]
        ]
        self.assertEqual(
            [run_name for run_name in displayed_names if run_name in expected_order],
            expected_order,
        )
        self.assertContains(response, 'data-order="1' + expected_order[0] + '"')
        self.assertContains(response, 'data-order="0' + expected_order[2] + '"')

    def test_assembly_home_shows_available_progress_percentage(self):
        self.client.login(username="TestUser", password="password")
        SequencingRun.objects.create(
            run_name="261202-vl00772",
            status="Processing",
            percent_complete=Decimal("67.25"),
        )

        response = self.client.get(reverse("cowbat:assembly_home"))

        self.assertContains(response, "67%")

    def test_assembly_home_hides_split_parent_and_keeps_subruns_visible(self):
        self.client.login(username="TestUser", password="password")
        parent = SequencingRun.objects.create(
            run_name="261201-vl00772",
            status="Processing",
            nextseq=True,
        )
        subrun = SequencingRun.objects.create(
            run_name="261201-vl00772-1",
            status="Complete",
            nextseq=True,
        )

        response = self.client.get(reverse("cowbat:assembly_home"))

        displayed_names = {
            run.run_name for run in response.context["sequencing_runs"]
        }
        self.assertNotIn(parent.run_name, displayed_names)
        self.assertIn(subrun.run_name, displayed_names)

    def test_cowbat_processing_login_required(self):
        resp = self.client.get(
            reverse(
                "cowbat:cowbat_processing", kwargs={"sequencing_run_pk": 1}
            )
        )
        self.assertEqual(
            resp.status_code, 302
        )  # Should get 302 redirected if user is not logged in.

    def test_cowbat_processing_404_no_run(self):
        self.client.login(username="TestUser", password="password")
        resp = self.client.get(
            reverse(
                "cowbat:cowbat_processing", kwargs={"sequencing_run_pk": 123}
            )
        )
        self.assertEqual(resp.status_code, 404)

    def test_realtime_validate_login_required(self):
        resp = self.client.get(
            reverse("cowbat:verify_realtime", kwargs={"sequencing_run_pk": 1})
        )
        self.assertEqual(
            resp.status_code, 302
        )  # Should get 302 redirected if user is not logged in.

    # TODO: Fix these tests, they don't work (but the code itself is fine)
    """
    def test_realtime_validate_no_strains_selected(self):
        data = {'realtime_select': []}
        self.client.login(username='TestUser', password='password')
        resp = self.client.post(
            "cowbat:verify_realtime",
            data,
            kwargs={"sequencing_run_pk": 1},
        )
        self.assertEqual(
            resp.status_code, 200
        )  # Make sure page actually loads.
        run_one = SequencingRun.objects.get(run_name='181213_TEST')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0001'], 'False')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0002'], 'False')

    def test_realtime_validate_all_strains_selected(self):
        data = {'realtime_select': ['2222-SEQ-0001', '2222-SEQ-0002']}
        self.client.login(username='TestUser', password='password')
        resp = self.client.post(
            "cowbat:verify_realtime",
            data,
            kwargs={"sequencing_run_pk": 1},
        )
        self.assertEqual(
            resp.status_code, 200
        )  # Make sure page actually loads.
        run_one = SequencingRun.objects.get(run_name='181213_TEST')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0001'], 'True')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0002'], 'True')

    def test_realtime_validate_one_strain_selected(self):
        data = {'realtime_select': ['2222-SEQ-0001']}
        self.client.login(username='TestUser', password='password')
        resp = self.client.post(
            "cowbat:verify_realtime",
            data,
            kwargs={"sequencing_run_pk": 1},
        )
        self.assertEqual(
            resp.status_code, 200
        )  # Make sure page actually loads.
        run_one = SequencingRun.objects.get(run_name='181213_TEST')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0001'], 'True')
        self.assertEqual(run_one.realtime_strains['2222-SEQ-0002'], 'False')
    """
