FROM nvidia/cuda:12.9.1-devel-ubuntu24.04 AS qwentts
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git cmake build-essential && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git clone https://github.com/ServeurpersoCom/qwentts.cpp.git . \
    && git checkout 2edb35f87b709a070b2d5379f77e5c52a1daa585 \
    && git submodule update --init --recursive --depth 1 \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON -DGGML_NATIVE=OFF -DBUILD_SHARED_LIBS=OFF \
    && cmake --build build --target qwen-tts -j2

FROM nvidia/cuda:12.9.1-runtime-ubuntu24.04
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 VOICE_DEVICE=cuda
# MLX's runtime compiler needs the CUDA headers for fused kernels.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cuda-cudart-dev-12-9 python3-venv ffmpeg libgomp1 \
    libopenblas0-pthread liblapacke libportaudio2 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/voice
COPY requirements-common.txt requirements-bot.txt ./
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir 'mlx[cuda12]==0.32.4' -r requirements-common.txt
ENV PATH="/opt/venv/bin:${PATH}"
COPY --from=qwentts /src/build/qwen-tts .cache/qwentts.cpp/build/qwen-tts
COPY voice.py linux_tts.py model_runtime.py transcribe.py subtitles.py billing.py bot_media.py sqs_rpc.py ./
RUN python voice.py download && python voice.py download --model voxcpm2 && python transcribe.py download
CMD ["python", "-u", "sqs_rpc.py"]
