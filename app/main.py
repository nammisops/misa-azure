"""MISA orders API."""

from fastapi import FastAPI

from app.config import settings

app = FastAPI(title="MISA Orders API")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}
