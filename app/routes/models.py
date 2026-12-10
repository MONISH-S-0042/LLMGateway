from fastapi import APIRouter, Request

from app.schemas import ModelList, ModelObject

from app.auth import CallerDep

router = APIRouter()
 
@router.get("/v1/models")
async def list_models(request: Request, caller: CallerDep) -> ModelList:
    providers = request.app.state.providers
    data = [
        ModelObject(id=entry.id, owned_by=entry.provider)
        for entry in request.app.state.catalog.values()
        if entry.provider in providers and caller.allows(entry.id)
    ]
    return ModelList(data=data)
