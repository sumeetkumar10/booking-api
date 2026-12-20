from fastapi import APIRouter

from app.api.v1 import auth, bookings, resources, users

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(resources.router)
api_router.include_router(bookings.router)
