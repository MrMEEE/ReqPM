FROM image-registry.openshift-image-registry.svc:5000/reqpm/reqpm-runtime-builder:latest

USER 1001
COPY requirements.txt /tmp/reqpm-ai-requirements.txt
RUN CMAKE_BUILD_PARALLEL_LEVEL=2 CMAKE_ARGS="-DGGML_NATIVE=OFF" \
    pip install --no-cache-dir -r /tmp/reqpm-ai-requirements.txt
