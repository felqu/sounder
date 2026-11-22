# Telegram-бот на EC2 и воркер на Windows

В Стокгольме (`eu-north-1`) инстанс `i-06d6dc570ccc1befc` принимает Telegram-сообщения. Бот пишет входные файлы в S3 и отправляет идентификатор задания в SQS. Домашний компьютер читает очередь по исходящему HTTPS, выполняет модель, записывает результат в S3 и уведомляет бота через вторую очередь. Публичный IP или проброс портов на домашнем роутере не требуется.

## 1. Создайте ресурсы AWS

1. Войдите в аккаунт `055896257478`, выберите регион **Europe (Stockholm)**. Откройте **CloudFormation → Create stack → With new resources → Upload a template file**. Загрузите `deploy/voice-aws.yaml` из проекта. Если указанные в шаблоне ресурсы уже существуют, сначала сверьте их имена и права. CloudFormation не присоединяет существующие ресурсы автоматически.
2. Назовите стек `voice-telegram`, на шаге подтверждения разрешите создание IAM-ресурсов с заданными именами. Нужны права на создание стека, SQS, S3 и IAM. Дождитесь **CREATE_COMPLETE**. На вкладке **Outputs** появятся URL очередей, имя бакета, профиль EC2 и ARN политики воркера.
3. В **EC2 → Instances** выделите `i-06d6dc570ccc1befc` → **Actions → Security → Modify IAM role**. Выберите профиль из вывода **InstanceProfile** и сохраните. Бот получает временные ключи через роль EC2.
4. Для отдельного аккаунта Free Plan откройте **IAM → Users → Create user**. Имя — `voice-worker`, доступ к консоли оставьте выключенным. Через **Attach policies directly** назначьте только созданную стеком политику `VoiceQueueWorker`. В карточке пользователя откройте **Security credentials → Create access key → Application running outside AWS**. Сохраните Access key ID и Secret access key для ввода в WSL. Этот ключ действует до отключения или удаления. Храните его только на рабочей машине в профиле AWS CLI, отдельно от исходников. Создавать AWS Organization для этой схемы не требуется.
5. Для EC2 оставьте исходящий HTTPS к Telegram, SQS и S3. Для SSH разрешите TCP 22 с вашего административного IP. Бот использует long polling, входящий HTTP для него открывать не требуется.

Шаблон создаёт стандартные очереди `voice-requests` и `voice-replies`, закрытый бакет с очисткой префикса `voice-rpc/` через сутки, профиль бота и отдельную политику воркера. Сверьте Outputs со значениями ниже. Включённое у службы автозапускание сработает при следующей загрузке EC2. Для первого запуска используйте шаг 5. Расходы EC2, EBS, публичного IPv4, S3 и запросов SQS учитываются раздельно. Остаток кредитов смотрите в Billing.

## 2. Подготовьте Windows

Далее предполагается Windows 10/11 x64 с WSL 2, виртуализацией и исходящим интернетом. Этот вариант использует CPU. Для начала удобно иметь около 20 ГиБ свободного диска и выделить WSL порядка 8 ГиБ памяти, если позволяет компьютер.

В **PowerShell от администратора**:

```powershell
wsl --install -d Ubuntu-24.04
wsl --update
wsl -l -v
```

Перезагрузите Windows, если появится запрос. Откройте Ubuntu, создайте пользователя. Если в последнем столбце указана версия 1, выполните в PowerShell `wsl --set-version Ubuntu-24.04 2`. [Установка WSL](https://learn.microsoft.com/windows/wsl/install)

На машине, где уже хранится SSH-ключ EC2, скачайте архив:

```sh
scp -i site.pem ubuntu@51.20.53.78:/home/ubuntu/voice-worker.tgz .
```

Перенесите **только архив** в `Downloads` пользователя Windows. Внутри есть код воркера, SSH-ключ и токен Telegram исключены. Дальнейшие команды выполняйте **в Ubuntu WSL**. В пути замените `WINDOWS_USER` на имя каталога своего пользователя.

```bash
mkdir -p ~/voice_generation
cd ~/voice_generation
tar -xzf /mnt/c/Users/WINDOWS_USER/Downloads/voice-worker.tgz
sudo apt-get update
sudo apt-get install -y python3-venv git cmake build-essential ffmpeg libopenblas0-pthread liblapacke libportaudio2 fonts-dejavu-core curl unzip
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p .cache
git clone https://github.com/ServeurpersoCom/qwentts.cpp.git .cache/qwentts.cpp
git -C .cache/qwentts.cpp checkout 2edb35f87b709a070b2d5379f77e5c52a1daa585
git -C .cache/qwentts.cpp submodule update --init --recursive --depth 1
cmake -S .cache/qwentts.cpp -B .cache/qwentts.cpp/build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON
cmake --build .cache/qwentts.cpp/build --target qwen-tts -j2
.venv/bin/python voice.py download
.venv/bin/python voice.py download --model voxcpm2
.venv/bin/python transcribe.py download
```

Qwen3-TTS использует GGML, VoxCPM2 и Qwen3-ASR используют CPU-сборку MLX. Проверьте озвучку напрямую, затем распознавание того же WAV:

```bash
wav=$(.venv/bin/python voice.py speak 'Привет, это проверка связи.' --language russian) && .venv/bin/python transcribe.py recognize "$wav" --language russian
```

## 3. Настройте доступ к AWS внутри WSL

Установите AWS CLI v2 в ту же Ubuntu, где будет запущен Python. Если `aws --version` уже показывает версию 2, пропустите установку.

```bash
tool_dir=$(mktemp -d)
curl -fL https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o "$tool_dir/aws.zip"
unzip -q "$tool_dir/aws.zip" -d "$tool_dir"
sudo "$tool_dir/aws/install"
```

Настройте именованный профиль в терминале WSL:

```bash
aws configure --profile voice-worker
```

Введите Access key ID и Secret access key пользователя `voice-worker`, регион `eu-north-1` и формат `json`. Проверьте доступ:

```bash
aws sts get-caller-identity --profile voice-worker
```

Проверьте аккаунт `055896257478` и имя пользователя `voice-worker` в ARN. Если ключ раскрыт, отключите его в IAM и выпустите новый. [Управление ключами IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_access-keys.html)

## 4. Запустите воркер

В **Ubuntu WSL**:

```bash
cd ~/voice_generation
umask 077
cat > .env <<'ENV'
AWS_PROFILE=voice-worker
AWS_DEFAULT_REGION=eu-north-1
SQS_REQUEST_URL=https://sqs.eu-north-1.amazonaws.com/055896257478/voice-requests
SQS_REPLY_URL=https://sqs.eu-north-1.amazonaws.com/055896257478/voice-replies
S3_BUCKET=voice-rpc-055896257478-eu-north-1
ENV
.venv/bin/python -u sqs_rpc.py
```

Оставьте терминал открытым. В ожидании работы процесс может ничего не печатать. После перезагрузки войдите в WSL и повторите последнюю команду из каталога проекта. Отключите сон Windows на время обслуживания запросов. Пока компьютер спит, задания ждут в очереди, а через 1800 секунд бот завершает ожидание конкретного запроса.

## 5. Включите бота на EC2 и проверьте доставку

Перед переключением остановите прежнюю копию `telegram_bot.py`, если она использует тот же токен. Сервер подготовлен с новой SQLite-базой. Если нужны прежние балансы, подписки, обязательные каналы или настройки пользователей, до первого запуска перенесите согласованную копию действующей базы (SQLite backup) в `/home/ubuntu/voice_generation/data/bot.sqlite3` с владельцем `ubuntu`.

Подключитесь с административной машины:

```bash
ssh -i site.pem ubuntu@51.20.53.78
sudo systemctl start voice-bot
systemctl is-active voice-bot
sudo journalctl -u voice-bot -n 40 --no-pager
```

В Telegram откройте бота, выберите «Озвучить» и отправьте короткую фразу. Результат успешной сквозной проверки — MP3 в том же чате. Проверьте субтитры коротким MP4 с речью и клонирование образцом голоса при доступном тарифе. Состояние `active` подтверждает работу процесса, а доставленный файл проверяет также обе очереди, бакет, модель и отправку в Telegram.

| Симптом | Что проверить |
|---|---|
| AccessDenied в журнале EC2 | Прикреплённый instance profile, совпадение имён и региона ресурсов с Outputs |
| InvalidClientTokenId или AccessDenied в WSL | Активность ключа, аккаунт, профиль внутри WSL и назначение VoiceQueueWorker |
| Задание ждёт, MP3 не приходит | Процесс sqs_rpc.py, режим сна Windows, загрузку модели и время обработки. В консоли SQS посмотрите метрики видимых и выполняющихся сообщений |
| Telegram сообщает Conflict | Запущен второй polling-процесс с тем же токеном |
| «Ошибка обработки модели» | Traceback в терминале WSL, наличие трёх наборов весов, FFmpeg и файла .cache/qwentts.cpp/build/qwen-tts |
