from fastapi.security import HTTPBearer
from utils.jwt_manager import validate_token
from fastapi import Request, HTTPException

ADMIN_ROLE = "ADMIN"


class JWTBearer(HTTPBearer):
    async def __call__(self, request: Request):
        auth = await super().__call__(request)
        payload = validate_token(auth.credentials)
        if payload.get('error'):
            raise HTTPException(status_code=403, detail=payload['error'])
        return payload


class AdminJWTBearer(JWTBearer):
    async def __call__(self, request: Request):
        payload = await super().__call__(request)
        if payload.get('role') != ADMIN_ROLE:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return payload
