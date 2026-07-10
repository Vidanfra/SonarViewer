#!/usr/bin/env python3
"""Start the SonarViewer server: http://localhost:8090"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8090, log_level="info")
