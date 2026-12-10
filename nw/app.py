from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import engine

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    status, body = await engine.handle(await request.body())
    return JSONResponse(body, status_code=status)
