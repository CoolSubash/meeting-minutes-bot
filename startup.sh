#!/bin/bash
# ffmpeg comes from the imageio-ffmpeg package, so nothing is installed at startup.
# One process (the F1 plan has one core and in-memory progress/rate limits) with 4 threads,
# so one meeting being processed (~20 s) doesn't block every other request.
exec gunicorn --bind=0.0.0.0 --workers 1 --threads 4 --timeout 600 app:app
