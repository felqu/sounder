FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3-venv git cmake build-essential ffmpeg libopenblas0-pthread liblapacke libportaudio2 fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/voice
COPY requirements.txt requirements-bot.txt ./
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH="/opt/venv/bin:${PATH}"
RUN mkdir -p .cache && git clone https://github.com/ServeurpersoCom/qwentts.cpp.git .cache/qwentts.cpp && git -C .cache/qwentts.cpp checkout 2edb35f87b709a070b2d5379f77e5c52a1daa585 && git -C .cache/qwentts.cpp submodule update --init --recursive --depth 1 && cmake -S .cache/qwentts.cpp -B .cache/qwentts.cpp/build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON && cmake --build .cache/qwentts.cpp/build --target qwen-tts -j2
COPY voice.py linux_tts.py model_runtime.py transcribe.py subtitles.py billing.py bot_media.py sqs_rpc.py ./
RUN python voice.py download && python voice.py download --model voxcpm2 && python transcribe.py download
CMD ["python", "-u", "sqs_rpc.py"]
