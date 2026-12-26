import uvicorn

from src.mcp_analytics.app import create_app
from src.mcp_analytics.config import Settings

settings = Settings.from_env()
app = create_app(settings)


if __name__ == "__main__":
    uvicorn.run(app, host=settings.host, port=settings.port)
