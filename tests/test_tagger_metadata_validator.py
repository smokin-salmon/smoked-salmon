import pytest

from salmon.errors import InvalidMetadataError
from salmon.tagger import metadata_validator_base


def _valid_metadata(**overrides):
    metadata = {
        "artists": [("Main Artist", "main"), ("Some Arranger", "arranger")],
        "tracks": {"1": {"1": {"artists": [("Main Artist", "main")]}}},
        "year": 2020,
        "rls_type": "Album",
        "genres": ["Electronic"],
        "source": "WEB",
        "label": "Test Label",
        "catno": None,
    }
    metadata.update(overrides)
    return metadata


def test_metadata_validator_accepts_arranger() -> None:
    metadata = _valid_metadata()

    result = metadata_validator_base(metadata)

    assert result is metadata
    assert ("Some Arranger", "arranger") in metadata["artists"]


@pytest.mark.parametrize("year", [None, ""])
def test_metadata_validator_takes_an_unknown_year(year) -> None:
    metadata = metadata_validator_base(_valid_metadata(year=year, source="CD"))

    assert metadata["year"] is None


def test_metadata_validator_still_refuses_a_year_that_is_not_a_number() -> None:
    with pytest.raises(InvalidMetadataError, match="not an integer"):
        metadata_validator_base(_valid_metadata(year="19xx"))


def test_metadata_validator_still_refuses_a_cd_before_1982() -> None:
    with pytest.raises(InvalidMetadataError, match="before 1982"):
        metadata_validator_base(_valid_metadata(year=1975, source="CD"))
