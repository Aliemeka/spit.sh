import uuid
from typing import List
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from database import get_session
from utils.jwt_auth import get_current_user
from crud.project import (
    create_project,
    get_user_projects,
    get_project_with_role,
)
from crud.link import (
    get_project_links,
    update_link,
    delete_link,
)
from schemas.projectSchema import ProjectCreate, ProjectResponse
from schemas.linkSchema import LinkPayload, LinkUpdate, LinkResponse, ProjectLinks
from services.link_service import (
    SlugTakenError,
    create_link_for_project,
    is_reserved_slug,
)
from services.entitlements import PlanLimitReached
from models.link import LinkTag

router = APIRouter(prefix="/projects", tags=["projects"])


async def _get_project_or_403(
    project_slug: str, user_id: uuid.UUID, session: AsyncSession
):
    found = await get_project_with_role(project_slug, user_id, session)
    if not found:
        raise HTTPException(status_code=404, detail="Project not found")
    project, role = found
    if role is None:
        raise HTTPException(
            status_code=403, detail="You do not have access to this project"
        )
    return project


@router.post("/", response_model=ProjectResponse, status_code=201)
async def create_new_project(
    payload: ProjectCreate,
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    return await create_project(payload, user_id, session)


@router.get("/", response_model=List[ProjectResponse])
async def list_projects(
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    rows = await get_user_projects(user_id, session)
    return [ProjectResponse(**row[0].model_dump(), links_count=row[1]) for row in rows]


@router.post("/{project_slug}/links", response_model=LinkResponse, status_code=201)
async def create_project_link(
    project_slug: str,
    payload: LinkPayload,
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    project = await _get_project_or_403(project_slug, user_id, session)

    try:
        return await create_link_for_project(payload, project.id, session)
    except SlugTakenError:
        raise HTTPException(status_code=409, detail="Slug already exists")
    except PlanLimitReached as exc:
        raise HTTPException(status_code=402, detail=exc.detail)


@router.get("/{project_slug}/links", response_model=ProjectLinks)
async def list_project_links(
    project_slug: str,
    tag: str | None = Query(default=None, description="Filter links by tag."),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Limit the number of results (1-100).",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Offset for pagination (must be >= 0).",
    ),
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    project = await _get_project_or_403(project_slug, user_id, session)

    links = await get_project_links(project.id, session, tag, limit, offset)
    return ProjectLinks(project_id=project.id, links=links)


@router.patch("/{project_slug}/links/{link_id}", response_model=LinkResponse)
async def update_project_link(
    project_slug: str,
    link_id: uuid.UUID,
    payload: LinkUpdate,
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    project = await _get_project_or_403(project_slug, user_id, session)

    if payload.slug and is_reserved_slug(payload.slug):
        raise HTTPException(status_code=409, detail="Slug already exists")

    link = await update_link(link_id, project.id, payload, session)
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    tag_rows = await session.execute(
        select(LinkTag.tag).where(LinkTag.link_id == link.id)
    )
    tags = [row[0] for row in tag_rows.all()]

    return LinkResponse(
        id=link.id,
        url=link.url,
        slug=link.slug,
        shortenUrl=link.shortenUrl,
        tags=tags,
        utm_source=link.utm_source,
        utm_medium=link.utm_medium,
        utm_campaign=link.utm_campaign,
        utm_term=link.utm_term,
        utm_content=link.utm_content,
        click_count=0,
        created_at=link.created_at,
    )


@router.delete("/{project_slug}/links/{link_id}", status_code=204)
async def delete_project_link(
    project_slug: str,
    link_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = uuid.UUID(current_user["sub"])
    project = await _get_project_or_403(project_slug, user_id, session)

    deleted = await delete_link(link_id, project.id, session)
    if not deleted:
        raise HTTPException(status_code=404, detail="Link not found")
