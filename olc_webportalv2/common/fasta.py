"""Helpers for preparing FASTA identifiers for BLAST."""


def normalize_blast_fasta_identifier(identifier: str) -> str:
    """Replace colons in a FASTA identifier so BLAST preserves it."""
    return identifier.replace(':', '_')


def normalize_blast_fasta_headers(fasta_text: str) -> str:
    """Normalize FASTA ID tokens while preserving sequence text and headers."""
    normalized_sources = {}
    normalized_lines = []

    for line in fasta_text.splitlines(keepends=True):
        if not line.startswith('>'):
            normalized_lines.append(line)
            continue

        line_content = line.rstrip('\r\n')
        line_ending = line[len(line_content):]
        header = line_content[1:]
        identifier = header.split(None, 1)[0] if header else ''
        if not identifier:
            normalized_lines.append(line)
            continue

        normalized_identifier = normalize_blast_fasta_identifier(
            identifier
        )
        previous_identifier = normalized_sources.get(normalized_identifier)
        if (
            previous_identifier is not None
            and previous_identifier != identifier
        ):
            raise ValueError(
                f'FASTA identifiers {previous_identifier!r} and '
                f'{identifier!r} collide after replacing colons with '
                'underscores.'
            )
        normalized_sources[normalized_identifier] = identifier
        normalized_lines.append(
            f'>{normalized_identifier}{header[len(identifier):]}{line_ending}'
        )

    return ''.join(normalized_lines)
