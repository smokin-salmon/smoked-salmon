from typing import TYPE_CHECKING, Any
from urllib import parse

import asyncclick as click
import humanfriendly

from salmon import cfg, interaction
from salmon.common.strings import numeric_id
from salmon.errors import RequestError, RequestFailedError

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

# What a Gazelle site answers (403) to an API key made without the scope an action needs.
_API_SCOPE_ERROR = "bad api scope"


async def check_requests(gazelle_site: "BaseGazelleApi", searchstrs: list[str]) -> int | None:
    """Search for requests on site and offer a choice to fill one.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings to find requests.

    Returns:
        Request ID if user chooses to fill one, None otherwise.
    """
    results = []
    if searchstrs:  # A title can give none (#931): nothing is searched then.
        results = await get_request_results(gazelle_site, searchstrs)
        if results is None:
            return None
        print_request_results(gazelle_site, results, " / ".join(searchstrs))
    # Should add an option to still prompt if there are no results.
    if results or cfg.upload.requests.always_ask_for_request_fill:
        request_id = await _prompt_for_request_id(gazelle_site, results)
        if request_id:
            confirmation = await _confirm_request_id(gazelle_site, request_id)
            if confirmation is True:
                return request_id
    return None


async def get_request_results(gazelle_site: "BaseGazelleApi", searchstrs: list[str]) -> list[dict[str, Any]] | None:
    """Get the request results from gazelle site.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings to find requests.

    Returns:
        List of request results, or None when the API key may not search requests: the search is optional, so a key
        made without the Requests scope skips it rather than failing the upload.
    """
    results = []
    for searchstr in searchstrs:
        try:
            response = await gazelle_site.api_call("requests", {"search": searchstr})
        except RequestFailedError as e:
            if _API_SCOPE_ERROR not in str(e).lower():
                raise
            click.secho(
                f"\nNot searching {gazelle_site.site_string}'s requests: your API key lacks the Requests scope. "
                "Give a new key that scope, or set check_requests = false under [upload.requests].",
                fg="yellow",
            )
            return None
        for req in response["results"]:
            if req not in results:
                results.append(req)
    return [item for item in results if item["categoryName"] == "Music"]


def print_request_results(gazelle_site: "BaseGazelleApi", results: list[dict[str, Any]], searchstr: str) -> None:
    """Print all the request search results.

    Args:
        gazelle_site: The tracker API instance.
        results: List of request result dicts from the API.
        searchstr: Combined search string for display.
    """
    if not results:
        click.secho(
            f"\nNo requests were found on {gazelle_site.site_string}",
            fg="green",
            nl=False,
        )
        click.secho(f" (searchstrs: {searchstr})", bold=True)
    else:
        click.secho(
            f"\nRequests were found on {gazelle_site.site_string}: ",
            fg="green",
            nl=False,
        )
        click.secho(f" (searchstrs: {searchstr})", bold=True)
        for r_index, r in enumerate(results):
            # Every field read first: a malformed result keeps its number, which the prompt reads, on one line.
            try:
                url = gazelle_site.request_url(r["requestId"])
                if len(r["artists"][0]) > 3:
                    r["artist"] = "Various Artists"
                else:
                    r["artist"] = ""
                    for a in r["artists"][0]:
                        r["artist"] += a["name"] + " "
                title, year, release_type = r["title"], r["year"], r["releaseType"]
                bitrates, formats = " or ".join(r["bitrateList"]), " or ".join(r["formatList"])
                media = " or ".join(r["mediaList"])
            except (KeyError, TypeError, IndexError):
                request_id = numeric_id(r.get("requestId")) if isinstance(r, dict) else None
                link = f" | {gazelle_site.request_url(request_id)}" if request_id is not None else ""
                click.secho(f" {r_index + 1:02d} >> This request could not be read{link}", fg="yellow")
                continue
            # User doesn't get to pick a zero index
            click.echo(f" {r_index + 1:02d} >> {url} | ", nl=False)
            click.secho(f"{r['artist']}", fg="cyan", nl=False)
            click.secho(f" - {title} ", fg="cyan", nl=False)
            click.secho(f"({year}) [{release_type}] ", fg="yellow")
            click.secho(f"Requirements: {bitrates} / ", nl=False)
            click.secho(f"{formats} / ", nl=False)
            click.secho(f"{media} / ")


def _request_options(gazelle_site: "BaseGazelleApi", results: list[dict[str, Any]]) -> list[interaction.Option]:
    """Every request of the results, as cards for salmon web, numbered as print_request_results numbers them.

    The CLI reads each of these numbers as its row, printed or not, so each is listed: a row that cannot be described
    (print_request_results skips it) shows its number, and its link when it has a request ID. The CLI never sees the
    description, so describing a row must not stop the question.
    """
    group = f"Requests on {gazelle_site.site_string}"
    described = []
    for n, r in enumerate(results, 1):
        try:
            link = gazelle_site.request_url(r["requestId"])
        except (KeyError, TypeError):
            link = None
        try:
            artists = r["artists"][0]
            artist = "Various Artists" if len(artists) > 3 else " ".join(a["name"] for a in artists)
            requirements = " / ".join(" or ".join(r[key]) for key in ("bitrateList", "formatList", "mediaList"))
            fields = [("Year", str(r["year"])), ("Release type", str(r["releaseType"])), ("Requirements", requirements)]
            if "bounty" in r:
                fields.append(("Bounty", humanfriendly.format_size(r["bounty"], binary=True)))
            label, card = f"{artist} - {r['title']}", interaction.Card(tuple(fields), link=link)
        except (KeyError, TypeError, ValueError, IndexError):
            label, card = f"Request {n}", interaction.Card(link=link) if link else None
        described.append(interaction.Option(str(n), label, group=group, card=card))
    return described


def _print_request_details(gazelle_site: "BaseGazelleApi", req: dict[str, Any]) -> None:
    """Print detailed information for a selected request.

    Args:
        gazelle_site: The tracker API instance.
        req: Request detail dict from the API.
    """
    click.secho("\nSelected Request:")
    click.secho(gazelle_site.request_url(req["requestId"]))
    click.secho(f" {req['artist']}", fg="cyan", nl=False)
    click.secho(f" - {req['title']} ", fg="cyan", nl=False)
    click.secho(f"({req['year']})", fg="yellow")
    click.secho(f" - {req['requestorName']} ", fg="cyan", nl=False)

    bounty: int = 0
    if "totalBounty" in req:
        bounty = req["totalBounty"]
    elif "bounty" in req:
        bounty = req["bounty"]

    bounty_str = humanfriendly.format_size(bounty, binary=True)
    click.secho(bounty_str, fg="cyan")

    click.secho(f"Allowed Bitrate: {' | '.join(req['bitrateList'])}")
    click.secho(f"Allowed Formats: {' | '.join(req['formatList'])}")
    if "CD" in req["mediaList"]:
        req["mediaList"].remove("CD")
        if req.get("logCue"):
            # RED provides a pre-formatted logCue string
            req["mediaList"].append(f"CD {req.get('logCue')}")
        else:
            # OPS provides separate fields
            cd_parts = ["CD"]
            if req.get("needLog"):
                cd_parts.append(f"Log ({req.get('minLogScore', 100)}%)")
            if req.get("needCue"):
                cd_parts.append("Cue")
            if req.get("needLogChecksum"):
                cd_parts.append("Checksum")
            req["mediaList"].append(" + ".join(cd_parts))
    click.secho(f"Allowed   Media: {' | '.join(req['mediaList'])}")
    click.secho(
        "Description:",
        fg="cyan",
    )
    description = req["bbDescription"].splitlines(True)

    # Should probably be refactored out and a setting.
    line_limit = 5
    num_lines = len(description)
    if num_lines > line_limit:
        description = "".join(description[:line_limit]) + f"...{num_lines - line_limit} more lines..."
    else:
        description = "".join(description)
    click.echo(description)


async def _prompt_for_request_id(gazelle_site: "BaseGazelleApi", results: list[dict[str, Any]]) -> int | None:
    """Prompt the user to choose a request to fill.

    Args:
        gazelle_site: The tracker API instance.
        results: List of request result dicts from the search.

    Returns:
        The selected request ID, or None if the user declines.
    """
    options = interaction.Options(
        (*_request_options(gazelle_site, results), interaction.Option("n", "Don't fill")),
        free_text=interaction.FreeText("Request URL or ID", ids=True),
    )
    while True:
        request_id = await interaction.prompt(
            click.style("\nFill a request? Choose from results, paste a url, or do[n]t.", fg="magenta"),
            default="N",
            options=options,
        )
        # ASCII digits: isdecimal() alone also takes "٣".
        if request_id.strip().isascii() and request_id.strip().isdecimal():
            raw_input = int(request_id)
            list_index = max(0, raw_input - 1)  # 1-based → 0-based, clamp to 0
            if list_index < len(results):
                request_number = numeric_id(results[list_index].get("requestId"))
                if request_number is None:
                    click.secho(
                        f"Result {list_index + 1} has no request ID: pick another, or paste a request URL.", fg="red"
                    )
                    continue
                return request_number
            else:
                click.echo(f"Interpreting {raw_input} as a request id")
                return raw_input

        elif request_id.strip().lower().startswith(gazelle_site.base_url + "/requests.php"):
            parsed_id = parse.parse_qs(parse.urlparse(request_id).query).get("id", [""])[0]
            if parsed_id.isascii() and parsed_id.isdecimal():
                return int(parsed_id)
            click.secho("That URL names no request: paste a request's URL, its ID, or [n]o.", fg="red")
        elif request_id.lower().startswith("n") or not request_id.strip():
            click.echo("Not filling a request")
            return None
        else:
            click.secho(f"'{request_id.strip()}' is not a request: paste its URL, its ID, or [n]o.", fg="red")


async def _confirm_request_id(gazelle_site: "BaseGazelleApi", request_id: str | int) -> bool:
    """Have the user decide whether or not they want to fill request.

    Args:
        gazelle_site: The tracker API instance.
        request_id: The request ID to confirm.

    Returns:
        True if user confirms, False otherwise.
    """
    try:
        req = await gazelle_site.api_call("request", {"id": request_id})
        req["artist"] = ""
        if len(req["musicInfo"]["artists"]) > 3:
            req["artist"] = "Various Artists"
        else:
            for a in req["musicInfo"]["artists"]:
                req["artist"] += a["name"] + " "
    except RequestError as err:
        # Never "does not exist": a redirect, an oversized answer or any failure raises RequestFailedError too.
        click.secho(f"Could not fetch request {request_id} from {gazelle_site.site_string}: {err}", fg="red")
        raise click.Abort from None
    _print_request_details(gazelle_site, req)
    if await interaction.assume_defaults():
        return True

    while True:
        resp = (
            await interaction.prompt(
                click.style("\nAre you sure you would you like to fill this request [Y]es, [n]o", fg="magenta"),
                default="Y",
                options=interaction.Options(
                    (interaction.Option("y", "Fill this request"), interaction.Option("n", "Don't fill it"))
                ),
            )
        )[0].lower()
        if resp == "y":
            return True
        elif resp == "n":
            click.secho("Not filling this request", fg="red")
            return False
