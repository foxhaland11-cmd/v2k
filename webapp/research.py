"""Research catalog HTTP routes."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from bili2text.storage import StateBusyError
from . import analysis_results, research_catalog
from .config_service import load_config


router = APIRouter(prefix="/api/research")


class ResearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Person(ResearchInput):
    id: str | None = None
    name: str = Field(min_length=1, max_length=200)


class Domain(Person):
    scope: str = Field(default="", max_length=2000)


class EntityRef(ResearchInput):
    collection: Literal["people", "domains"]
    id: str = Field(min_length=1, max_length=200)


class EntitySelection(ResearchInput):
    items: list[EntityRef] = Field(min_length=1)


class Manuscript(ResearchInput):
    key: str = Field(min_length=1, max_length=300)


class Account(ResearchInput):
    person_id: str
    account_key: str = Field(min_length=1, max_length=500)


class Assignment(Manuscript):
    person_id: str
    status: Literal["本人发言", "转述", "仅提及", "待确认"]
    cleanup_id: str | None = Field(default=None, min_length=1, max_length=100)
    start: int | None = Field(default=None, ge=1, strict=True)
    end: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def validate_range(self):
        provided = (self.cleanup_id is not None, self.start is not None, self.end is not None)
        if any(provided) and not all(provided):
            raise ValueError("片段标注需要整理稿 ID、起始段号和结束段号")
        return self


class DomainSource(Manuscript):
    domain_id: str


class Origin(Manuscript):
    source_group: str = Field(min_length=1, max_length=300)


@router.get("")
def catalog():
    return research_catalog.catalog(load_config())


@router.get("/cleanups")
def cleanups(key: str = Query(min_length=1, max_length=300)):
    return research_catalog.cleanups(load_config(), key)


def _put(table, body):
    try:
        return research_catalog.put(load_config(), table, body.model_dump())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StateBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/people")
def put_person(body: Person):
    return _put("people", body)


@router.post("/domains")
def put_domain(body: Domain):
    return _put("domains", body)


@router.post("/accounts")
def put_account(body: Account):
    return _put("accounts", body)


@router.post("/entities/delete")
def delete_entities(body: EntitySelection):
    return {"deleted": research_catalog.delete_entities(load_config(), body.items)}


@router.post("/assignments")
def put_assignment(body: Assignment):
    return _put("assignments", body)


@router.post("/domain-sources")
def put_domain_source(body: DomainSource):
    return _put("domain_sources", body)


@router.post("/origins")
def put_origin(body: Origin):
    return _put("origins", body)


@router.get("/results/{result_id}")
def forward(result_id: str):
    cfg = load_config()
    result = analysis_results.result_links(cfg, result_id)
    if result is None:
        raise HTTPException(404, "没有这份研究成果")
    if result["links"]:
        research_catalog.annotate_sources(cfg, (item for link in result["links"] for item in link["evidence"]))
    return result


@router.get("/evidence/{evidence_id}")
def reverse(evidence_id: str):
    cfg = load_config()
    result = analysis_results.evidence_links(cfg, evidence_id)
    if result is None:
        raise HTTPException(404, "没有这条研究证据")
    research_catalog.annotate_sources(cfg, [result])
    return result


@router.get("/claims/{claim_id}")
def claim(claim_id: str):
    result = analysis_results.claim_links(load_config(), claim_id)
    if result is None:
        raise HTTPException(404, "没有这条研究观点")
    return result


@router.delete("/{relation}/{identifier}")
def unlink(relation: Literal["accounts", "assignments", "domain-sources", "origins"], identifier: str):
    try:
        return research_catalog.unlink(load_config(), relation.replace("-", "_"), identifier)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
