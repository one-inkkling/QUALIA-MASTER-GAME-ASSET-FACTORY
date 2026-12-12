# QUALIA Master Game Asset Factory engine + studio (cloud). Build context: repository root.
# Blender and ComfyUI are not inside this image: point QUALIA_COMFY_URL at a ComfyUI server if you have one.
# Without it, slicing, SVG tracing, the relief-mesh 3D fallback and the studio all still work.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" websockets opencv-python-headless numpy pillow requests \
    python-multipart trimesh shapely scipy mapbox-earcut
WORKDIR /app
COPY qualia_local_bridge.py qualia_twin_avatar_forge.py /app/
COPY server/asset_compiler_server.py /app/server/
COPY studio_dist/ /app/studio_dist/
COPY blender_assets/ /app/blender_assets/
ENV QUALIA_DATA_DIR=/data BROKER_URL=http://broker:8700
VOLUME /data
EXPOSE 8717
HEALTHCHECK --interval=15s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8717/api/v1/ping', timeout=2).status == 200 else 1)"
CMD ["python", "qualia_local_bridge.py", "--no-browser", "--host", "0.0.0.0", "--port", "8717"]
