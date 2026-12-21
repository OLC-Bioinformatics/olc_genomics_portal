import unittest

from olc_webportalv2.common.fasta import (
    normalize_blast_fasta_headers,
    normalize_blast_fasta_identifier,
)


class BlastFastaNormalizationTests(unittest.TestCase):
    def test_normalizes_identifier_only_and_preserves_header_and_sequences(self):
        fasta = (
            '>CP007492.1:1216156-1216914 description:preserved\r\n'
            'acgt\r\n'
            '>another:target\n'
            'TGCA'
        )

        self.assertEqual(
            normalize_blast_fasta_headers(fasta),
            '>CP007492.1_1216156-1216914 description:preserved\r\n'
            'acgt\r\n'
            '>another_target\n'
            'TGCA',
        )

    def test_rejects_distinct_ids_that_collide_after_normalization(self):
        with self.assertRaisesRegex(ValueError, 'collide'):
            normalize_blast_fasta_headers(
                '>gene:target\nACGT\n>gene_target\nTGCA\n'
            )

    def test_normalizes_a_single_identifier(self):
        self.assertEqual(
            normalize_blast_fasta_identifier('gene:target'),
            'gene_target',
        )
