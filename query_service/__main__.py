import os

import uvicorn

from query_service.api import app

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("QUERY_PORT", "8002")))
