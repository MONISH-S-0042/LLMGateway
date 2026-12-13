from fastapi import APIRouter, Request

from app.auth import CallerDep
from app.schemas import ModelList, ModelObject

router = APIRouter()


@router.get("/v1/models")
async def list_models(request: Request, caller: CallerDep) -> ModelList:
    state = request.app.state
    data = [
        ModelObject(id=entry.id, owned_by=entry.provider)
        for entry in state.catalog.values()
        if entry.provider in state.providers and caller.allows(entry.id)
    ]
    data += [
        ModelObject(id=alias.name, owned_by="gateway")
        for alias in state.aliases.values()
        if state.catalog[alias.default].provider in state.providers
        and caller.allows(alias.default)
    ]
    return ModelList(data=data)
