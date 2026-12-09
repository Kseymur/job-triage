"""What every job source shares (see the `add-job-source` skill)."""


class SourceError(Exception):
    """A source cannot be read (auth, captcha, repeated failures). The worker logs it
    and continues with the other sources."""
