"""Offline tests. Tavily and DeepSeek are replaced with scripted HTTP answers."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent  # noqa: E402
import geography  # noqa: E402
import main  # noqa: E402
from models import ResearchReport  # noqa: E402
from report import render_markdown  # noqa: E402


def lead(name, **changes):
    return {
        "business_name": name,
        "town": "Paris",
        "website_status": "no_discoverable_website",
        "activity_status": "likely_active",
        "locality_tier": "tier_a_exact_town",
        "evidence_quality": 4,
        "business_legitimacy": 4,
        "service_value": 4,
        "local_fit": 4,
        "evidence": ["Listed in a directory"],
        "source_urls": ["https://example.com/listing"],
        "reasoning": "Active, no site found.",
        **changes,
    }


def reply(*leads, exclusions=(), **extra):
    report = {"target": "whatever", "method_note": "Judged.", "leads": list(leads), "exclusions": list(exclusions)}
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(report)}, **extra}]}


class Services:
    def __init__(self):
        self.model = []  # scripted answers: a dict, an HTTP status, or an exception; the last one repeats
        self.search = lambda body: {"results": [{"url": f"https://example.com/{body['query']}", "content": "x"}]}
        self.queries, self.model_calls, self.headers = [], [], []

    def __call__(self, request):
        body = json.loads(request.content)
        if request.url.host == "api.tavily.com":
            self.queries.append(body["query"])
            self.headers.append(request.headers)
            assert "api_key" not in body
            answer = self.search(body)
        else:
            self.model_calls.append(body)
            answer = self.model.pop(0) if len(self.model) > 1 else self.model[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, json={}, request=request)
        return httpx.Response(200, json=answer, request=request)


@pytest.fixture
def services(monkeypatch):
    fake, real = Services(), httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake), **kw))
    monkeypatch.setattr(agent, "RETRY_DELAY_SECONDS", 0)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d")
    monkeypatch.delenv("RESEARCH_TOKEN", raising=False)
    return fake


def region(names, count=10, verify=False):
    towns = [town.model_dump() for town in geography.select_settlements(names)]
    return asyncio.run(agent.run_region_research("plumbers", towns, count, verify=verify))


def names(report):
    return [item.business_name for item in report.leads]


# ---------------------------------------------------------------- geography


def expand(*anchors):
    return asyncio.run(geography.expand_region(list(anchors)))


def test_region_does_not_depend_on_the_order_of_the_anchors():
    one = expand("Lexington", "Maysville", "Morehead", "Mount Sterling")
    other = expand("Lexington", "Morehead", "Maysville", "Mount Sterling")
    assert [town.name for town in one.settlements] == [town.name for town in other.settlements]
    assert not {"Lexington", "Maysville", "Morehead"} & {
        town.name for town in one.settlements if town.place_status == "incorporated_place"
    }


def test_a_town_in_both_sources_is_one_record_with_its_county():
    index = geography._load_index()["settlements"]
    paris = [town for town in index if town["name"] == "Paris"]
    assert [(town["county"], town["place_status"]) for town in paris] == [("Bourbon", "incorporated_place")]
    assert len(paris[0]["sources"]) == 2


def test_readme_counts_match_the_index():
    index = geography._load_index()["settlements"]
    text = (Path(main.__file__).parent / "README.md").read_text(encoding="utf-8")
    assert f"**{len(index):,} settlements**" in text
    assert f"**{sum(town.get('searchable', True) for town in index):,} are searchable**" in text


@pytest.mark.parametrize(
    "query, name, county",
    [
        ("Paris, KY", "Paris", "Bourbon"),
        ("Paris, Kentucky", "Paris", "Bourbon"),
        ("paris city", "Paris", "Bourbon"),
        ("Cave City", "Cave City", "Barren"),
        ("Salem", "Salem", "Livingston"),
        ("Salem, Morgan", "Salem", "Morgan"),
        ("Salem, Morgan County", "Salem", "Morgan"),
    ],
)
def test_place_names(query, name, county):
    [town] = geography.select_settlements([query])
    assert (town.name, town.county) == (name, county)


def test_a_name_shared_by_equals_asks_for_the_county():
    with pytest.raises(ValueError, match="ambiguous.*<County>"):
        geography.select_settlements(["Stringtown"])
    with pytest.raises(ValueError, match="Nowhere.*Elsewhere"):
        geography.select_settlements(["Nowhere", "Paris", "Elsewhere"])


# ---------------------------------------------------------------- research


def test_key_travels_in_a_header_and_shared_names_carry_their_county(services):
    services.model = [reply(lead("A"))]
    region(["Paris", "Salem, Morgan"])
    assert services.queries == [
        '"plumbers" "Paris, Kentucky" local business',
        '"plumbers" "Salem, Morgan County, Kentucky" local business',
    ]
    assert services.headers[0]["authorization"] == "Bearer t"


def test_one_failed_search_is_reported_not_fatal(services):
    services.search = lambda body: 500 if "Carlisle" in body["query"] else {"results": []}
    services.model = [reply(lead("A"))]
    report = region(["Paris", "Carlisle"])
    assert names(report) == ["A"]
    assert "1 of 2 web searches failed" in report.method_note


def test_all_searches_failing_is_an_error(services):
    services.search = lambda body: 401
    with pytest.raises(RuntimeError, match="Every web search failed"):
        region(["Paris"])
    assert services.model_calls == []


def test_busy_model_and_bad_json_are_retried(services):
    broken = {"choices": [{"finish_reason": "stop", "message": {"content": '{"leads": ['}}]}
    services.model = [503, broken, reply(lead("A"))]
    assert names(region(["Paris"])) == ["A"]


def test_refused_key_is_not_retried(services):
    services.model = [401]
    with pytest.raises(httpx.HTTPStatusError):
        region(["Paris"])
    assert len(services.model_calls) == 1


def test_truncated_report_says_what_to_do(services):
    services.model = [reply(lead("A"), finish_reason="length")]
    with pytest.raises(RuntimeError, match="fewer towns"):
        region(["Paris"])


def test_malformed_and_regional_leads_are_set_aside_with_a_reason(services):
    services.model = [
        reply(
            lead("Good"),
            lead("Bad", evidence_quality=9),
            lead("Far", locality_tier="tier_c_regional_or_unclear"),
            "not a lead",
        )
    ]
    report = region(["Paris"])
    assert names(report) == ["Good"]
    assert "Bad: dropped, the model's record was malformed (evidence_quality)" in report.exclusions
    assert "Far (Paris): locality regional or unclear" in report.exclusions


def test_best_leads_come_first_and_count_is_enforced(services):
    weak = lead("Weak", website_status="adequate_website", evidence_quality=1, service_value=1)
    services.model = [reply(weak, lead("Strong"), lead("Also strong"))]
    report = region(["Paris"], count=2)
    assert names(report) == ["Strong", "Also strong"]
    assert report.target == "plumbers in Paris, Kentucky"


def test_failed_verification_keeps_the_first_report(services):
    services.model = [reply(lead("A")), 500]
    report = region(["Paris"], verify=True)
    assert names(report) == ["A"]
    assert "nothing here was re-checked" in report.method_note
    assert any("Verification failed" in item for item in report.exclusions)


def test_verification_loses_nobody(services):
    many = [lead(f"Shop {number}") for number in range(14)]
    services.model = [
        reply(*many, exclusions=["Old: closed"]),
        reply(*many[:10], exclusions=["Shop 10, LLC: duplicate"]),
    ]
    report = asyncio.run(agent.run_research("plumbers", "Paris, Kentucky", 50))
    assert sorted(names(report)) == sorted(f"Shop {n}" for n in range(14) if n != 10)
    notes = {item.business_name: item.verification_notes or "" for item in report.leads}
    assert "left this candidate out" in notes["Shop 11"]
    assert "outside the first 12" in notes["Shop 13"]
    assert "Old: closed" in report.exclusions


# ---------------------------------------------------------------- report, API, command line


def test_table_survives_pipes_and_line_breaks():
    report = ResearchReport(target="t", method_note="", leads=[lead("A | B", reasoning="one\ntwo")])
    row = next(line for line in render_markdown(report).splitlines() if "A \\| B" in line)
    assert row.endswith("one two |")


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    return TestClient(main.app)


def test_every_named_town_is_searched(services, client):
    services.model = [reply(lead("A"))]
    towns = ["Paris", "Cynthiana", "Flemingsburg", "Carlisle", "Maysville", "Morehead"]
    body = {"category": "plumbers", "settlement_names": towns}
    assert client.post("/research-region", json=body).status_code == 200
    assert len(services.queries) == 6
    services.queries.clear()
    client.post("/research-region", json={"category": "plumbers", "anchors": ["Lexington", "Maysville", "Morehead"]})
    assert len(services.queries) == 5


def test_service_failure_is_a_502_that_names_the_service(services, client):
    services.model = [402]
    answer = client.post("/research", json={"category": "plumbers", "location": "Paris, Kentucky"})
    assert (answer.status_code, answer.json()["detail"]) == (502, "The model service returned HTTP 402.")


def test_token(client, monkeypatch):
    monkeypatch.setenv("RESEARCH_TOKEN", "secret")
    body = {"anchors": ["Lexington", "Maysville", "Morehead"]}
    assert client.post("/expand-region", json=body).status_code == 401
    assert client.post("/expand-region", json=body, headers={"Authorization": "Bearer secret"}).status_code == 200
    with pytest.raises(main.HTTPException):
        main._check_token("Bearer sécret")


def test_command_line_reads_dotenv_and_writes_the_report(services, tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("TAVILY_API_KEY=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TAVILY_API_KEY")
    monkeypatch.setattr(sys, "argv", ["lead-research", "--category", "plumbers", "--location", "Paris, Kentucky"])
    services.model = [reply(lead("A"))]
    main.cli()
    assert services.headers[0]["authorization"] == "Bearer from-file"
    assert "| A |" in (tmp_path / "reports/latest.md").read_text()

    services.model = [401]
    with pytest.raises(SystemExit) as stopped:
        main.cli()
    assert stopped.value.code == 1
