# Windows-воркер без WSL

Этот вариант запускает текущий воркер на Windows x64 через Docker Desktop с Hyper-V. Все команды вводятся в PowerShell. В контейнере работает Linux и используются CPU компьютера и исходящее HTTPS-соединение. Серый IP подходит. Если нужен именно запуск через Windows python.exe или ускорение NVIDIA, текущий архив для этого потребуется адаптировать.

## 1. Подготовьте Windows

Проверьте редакцию через `winver`. Для этого пути подойдёт поддерживаемая Windows 11 Pro или Enterprise x64 с аппаратной виртуализацией. В Windows Home этот вариант с Hyper-V недоступен. Ориентир для компьютера — 16 ГиБ RAM и 30 ГиБ свободного места под сборку и модели.

В PowerShell **от администратора** включите Hyper-V:

```powershell
Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V -All
```

Перезагрузите компьютер. Установите Docker Desktop из официального установщика в режиме **All users**, выберите движок **Hyper-V** и режим **Linux containers**. В Settings → General флажок **Use the WSL 2 based engine** должен быть снят. В Resources выделите около 8 ГиБ RAM или больше при наличии памяти. Запустите Docker Desktop и проверьте из обычного PowerShell:

```powershell
docker info --format '{{.OSType}}/{{.Architecture}}'
```

Ожидается Linux на x86_64. [Требования и установка Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/)

## 2. Заберите архив

С машины, где уже находится site.pem, выполните команду из каталога с ключом:

```powershell
scp -i site.pem ubuntu@51.20.53.78:/home/ubuntu/voice-worker.tgz .
```

Скопируйте архив в папку Downloads на Windows. Для сборки создайте отдельный каталог, в котором будут только архив и Dockerfile:

```powershell
$work = Join-Path $HOME 'voice-worker-build'
New-Item -ItemType Directory -Force $work | Out-Null
Set-Location $work
Copy-Item "$HOME\Downloads\voice-worker.tgz" .
```

## 3. Соберите воркер и скачайте модели

В том же окне PowerShell выполните блок целиком. Сборка закрепляет версию движка, которую ожидает этот архив. Три модели скачиваются один раз при сборке образа. Первый запуск сборки может занять продолжительное время.

```powershell
@'
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3-venv git cmake build-essential ffmpeg libopenblas0-pthread liblapacke libportaudio2 fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/voice
COPY voice-worker.tgz /tmp/project.tgz
RUN tar xzf /tmp/project.tgz && rm /tmp/project.tgz
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH="/opt/venv/bin:${PATH}"
RUN mkdir -p .cache && git clone https://github.com/ServeurpersoCom/qwentts.cpp.git .cache/qwentts.cpp && git -C .cache/qwentts.cpp checkout 2edb35f87b709a070b2d5379f77e5c52a1daa585 && git -C .cache/qwentts.cpp submodule update --init --recursive --depth 1 && cmake -S .cache/qwentts.cpp -B .cache/qwentts.cpp/build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON && cmake --build .cache/qwentts.cpp/build --target qwen-tts -j2
RUN python voice.py download && python voice.py download --model voxcpm2 && python transcribe.py download
CMD ["python", "-u", "sqs_rpc.py"]
'@ | Set-Content -Encoding ascii Dockerfile
docker build --platform linux/amd64 --progress plain -t voice-worker:local .
```

Проверьте озвучку и распознавание до подключения очередей. Последняя команда выведет текст расшифровки. Тестовые файлы остаются во временном контейнере и удаляются после теста.

```powershell
docker run --rm voice-worker:local sh -ec 'python voice.py speak Привет --language russian --output /tmp/check.wav && python transcribe.py recognize /tmp/check.wav --language russian && cat outputs/transcript-*.txt'
```

## 4. Дайте воркеру доступ к AWS

Для IAM-пользователя **voice-worker** используйте политику **VoiceQueueWorker**, созданную стеком. В IAM → Users → voice-worker → Security credentials создайте access key для приложения вне AWS, если ключа ещё нет. Для этого воркеру не нужны AWS Organizations или токен Telegram.

Установите AWS CLI v2 для Windows. После установки откройте новое окно PowerShell:

```powershell
winget install --id Amazon.AWSCLI -e
```

Чтобы контейнер получил только ключ воркера, создайте для него отдельный файл учётных данных:

```powershell
$creds = Join-Path $env:USERPROFILE '.aws\voice-worker-credentials'
New-Item -ItemType Directory -Force (Split-Path -Parent $creds) | Out-Null
$env:AWS_SHARED_CREDENTIALS_FILE = $creds
aws configure --profile voice-worker
aws configure list-profiles
aws sts get-caller-identity --profile voice-worker
```

В мастере введите Access key ID, Secret access key, регион `eu-north-1` и формат `json`. В ответе STS проверьте аккаунт `055896257478` и пользователя `voice-worker`. Файл содержит долговременный ключ. Храните его вне каталога сборки и репозитория. [Установка AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)

При ошибке `The config profile (voice-worker) could not be found` задайте `AWS_SHARED_CREDENTIALS_FILE` снова в текущем окне PowerShell и выполните `aws configure list-profiles`. Если `voice-worker` отсутствует, выполните `aws configure --profile voice-worker` и введите оба ключа. Compose использует файл из `%USERPROFILE%\.aws\voice-worker-credentials` при каждом запуске. [Профили и файлы AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html)

При ошибке `SignatureDoesNotMatch` проверьте источник ключей командой `aws configure list --profile voice-worker`. Для этого воркера ожидается `shared-credentials-file`. Повторите `aws configure --profile voice-worker` с Access Key ID и Secret Access Key из одной пары и повторно вызовите STS. Если исходный секрет утерян, создайте новую пару в IAM для того же пользователя. Если верная пара всё ещё даёт ошибку подписи, синхронизируйте часы в настройках даты и времени Windows. [Ошибки подписи в AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-chap-troubleshooting.html)

## 5. Запустите получение заданий

В PowerShell выполните команду целиком. Обратный апостроф в конце строки продолжает команду. После него не должно быть пробелов.

```powershell
$creds = Join-Path $env:USERPROFILE '.aws\voice-worker-credentials'
docker run -d --name voice-worker --restart unless-stopped `
  --mount "type=bind,source=$creds,target=/run/worker-credentials,readonly" `
  -e AWS_SHARED_CREDENTIALS_FILE=/run/worker-credentials `
  -e AWS_PROFILE=voice-worker `
  -e AWS_DEFAULT_REGION=eu-north-1 `
  -e SQS_REQUEST_URL=https://sqs.eu-north-1.amazonaws.com/055896257478/voice-requests `
  -e SQS_REPLY_URL=https://sqs.eu-north-1.amazonaws.com/055896257478/voice-replies `
  -e S3_BUCKET=voice-rpc-055896257478-eu-north-1 `
  voice-worker:local
docker ps --filter name=voice-worker
docker logs --tail 40 voice-worker
```

При пустой очереди журнал может оставаться пустым. После перезагрузки Windows воркер возобновит работу, когда запустится Docker Desktop. Для этого включите запуск Docker Desktop при входе в Windows. Пока компьютер спит, задания не обрабатываются.

## 6. Проверьте доставку

Если бот ещё выключен, после переноса нужной SQLite-базы и остановки прежней копии бота выполните на EC2 `sudo systemctl start voice-bot`. В Telegram откройте **@sounderrbot → Озвучить** и отправьте короткую фразу. Полученный MP3 проверяет всю цепочку. Для проверки остальных моделей отправьте короткое видео с речью для субтитров и образец голоса для клонирования при доступном тарифе.

Для диагностики в Windows используйте `docker logs -f voice-worker`, на EC2 — `sudo journalctl -u voice-bot -n 50 --no-pager`. При AccessDenied проверьте политику VoiceQueueWorker. При завершении контейнера с кодом 137 проверьте доступную Docker память. Остановить и повторно запустить установленный воркер можно командами `docker stop voice-worker` и `docker start voice-worker`.
