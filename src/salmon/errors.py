class ScrapeError(Exception):
    def __init__(self, message, payload=None):
        self.payload = payload
        super().__init__(message)


class AbortAndDeleteFolder(Exception):
    """The user chose to delete the music folder.

    With `ask_again`, `_delete_after_abort` asks once more on the terminal before deleting it.
    """

    def __init__(self, *, ask_again: bool = False) -> None:
        super().__init__()
        self.ask_again = ask_again


class SkipTracker(Exception):
    """The user skipped this tracker at its group questions: the run goes on to the next one."""


class UploadOnlyMissing(Exception):
    """The user chose to upload into this group only the formats its edition is missing (#1169).

    It carries the group, as the question printed it: the tracker's turn reads what the edition holds from it.
    """

    def __init__(self, group_id: int, group: dict) -> None:
        super().__init__(group_id)
        self.group_id = group_id
        self.group = group


class PickOtherResults(Exception):
    """The user went back from the metadata review to pick other metadata results."""


class UploadError(Exception):
    pass


class TrackCombineError(Exception):
    pass


class InvalidMetadataError(Exception):
    pass


class ImageUploadFailed(Exception):
    pass


class InvalidSampleRate(Exception):
    pass


class GenreNotInWhitelist(Exception):
    pass


class UpconvertCheckError(Exception):
    """Raised when an upconvert check cannot be performed on a file."""

    pass


class UpconvertCheckNotApplicable(UpconvertCheckError):
    """Raised for a file the upconvert check does not apply to (a 16bit FLAC): out of scope, not a failure."""


class NoncompliantFolderStructure(Exception):
    pass


class RequestError(Exception):
    pass


class RequestFailedError(RequestError):
    pass


class UnknownOutcomeError(RequestError):
    """A request that changes state on the tracker failed after it may have reached it.

    The tracker may or may not have acted on it, so it is not sent again.
    """

    pass


class RateLimitedError(RequestError):
    """The tracker rate limited a request and asks to wait longer than salmon waits for one request.

    Raised on a 429, which the tracker answers without acting on the request, or for an idempotent
    request, on another error status naming the rate limit. It is not sent again: the user tries
    again later.
    """

    pass


class LoginError(RequestError):
    pass


class TLSCertificateError(RequestError):
    """The TLS certificate of the host a request goes to could not be verified.

    It fails in the TLS handshake, before the request is written, so the tracker has not acted on it,
    and it is not sent again: what it is checked against (the CA certificates Python loads, the
    system clock) is on the user's machine, and gives the same answer on the next attempt.
    """

    def __init__(self, host: str, reason: str, tracker: str) -> None:
        super().__init__(f"TLS certificate verification failed for {host}: {reason}")
        self.host = host
        self.reason = reason
        # The site code, for salmon checkconf -t.
        self.tracker = tracker


class UploadRefusedError(RequestError):
    """The torrent cannot go to this tracker: no value on its form describes it, two of its files would share a path
    in the .torrent, or the .torrent cannot be written.

    Raised before the upload request and the authentication it needs, so the torrent is not uploaded
    to that tracker and other trackers are not affected.
    Earlier requests to that tracker (group search, request check) may already have been sent.
    """

    pass


class DryRunRefused(Exception):
    """A step that would send something ran during a dry run, and was stopped before it sent anything.

    Not a RequestError: the upload flow reads those as a failed upload and goes on to the next one.
    """

    pass


class EditedLogError(Exception):
    """Raised when a log file has been edited."""

    pass


class CRCMismatchError(Exception):
    """Raised when CRC values don't match between log and audio files."""

    pass


class LogCheckSkipped(Exception):
    """Raised when a log's CRCs can't be checked against the audio; not a verdict on the rip."""

    pass


class LogParserUnavailable(LogCheckSkipped):
    """Raised when salmon's log parser could not run at all: nothing to do with the log."""


class AmbiguousTrackOrderError(Exception):
    """Raised when retagging can't tell which file is which track from tags or folder layout."""

    pass


class NumberedTrackMoveError(Exception):
    """Raised when retagging would give files that carry their own track numbers other tracks' tags.

    ``moves`` holds ``(filename, its own "disc#" and "track#", track it would get, how that track was paired)``.
    """

    def __init__(self, moves):
        super().__init__(f"{len(moves)} numbered file(s) would be retagged as other tracks.")
        self.moves = moves
