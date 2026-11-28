import os
from dotenv import load_dotenv
from fastapi import FastAPI
from config.database import Base, engine
from routes.auth import auth_router
from routes.account import account_router
from routes.budget import budget_router
from routes.transaction import transaction_router
from routes.category import category_router
from routes.parameters import parameter_router
from routes.user import user_router
from routes.chart import chart_router
from middlewares.error_handler import ErrorHandler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse


load_dotenv()
# Create tables if they don't exist already
Base.metadata.create_all(bind=engine)
app = FastAPI()
app.title = "Finance Tracker API"
app.version = "0.0.1"

# Comma-separated list of allowed origins, e.g. "https://my-app.vercel.app,http://localhost:5173".
CORS_ORIGINS = [origin.strip() for origin in os.getenv("CORS_ORIGINS", "*").split(",") if origin.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,  # Auth uses Bearer headers, never cookies
    allow_methods=["*"],
    allow_headers=["*"],
)


app.add_middleware(ErrorHandler)
app.include_router(auth_router)
app.include_router(account_router)
app.include_router(budget_router)
app.include_router(category_router)
app.include_router(transaction_router)
app.include_router(parameter_router)
app.include_router(user_router)
app.include_router(chart_router)
