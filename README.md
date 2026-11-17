# Локальная озвучка, распознавание речи и субтитры

Утилита для macOS на Apple Silicon. Qwen3-TTS 1.7B CustomVoice поддерживает русский и ещё девять языков и сохраняет моно WAV PCM 16 бит, 24 кГц. VoxCPM2 озвучивает текст на русском и других языках, клонирует голос по образцу и сохраняет моно WAV PCM 16 бит, 48 кГц. Qwen3-ASR 0.6B распознаёт речь в аудио и видеофайлах, в том числе на русском. После загрузки весов модели работают локально через MLX. [Qwen3-TTS](https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit) · [VoxCPM2](https://huggingface.co/mlx-community/VoxCPM2-4bit) · [Qwen3-ASR](https://huggingface.co/mlx-community/Qwen3-ASR-0.6B-8bit)

## Установка

Из каталога проекта, с Python 3.14 и macOS 26 на Apple Silicon:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python voice.py download
.venv/bin/python voice.py download --model voxcpm2
.venv/bin/python transcribe.py download
```

В `.cache/` веса занимают около 3,1 ГБ для Qwen3-TTS, 2,3 ГБ для VoxCPM2 в 4-битной версии и 1 ГБ для Qwen3-ASR. Для MLX нужен доступ к Metal. Для чтения записей нужен FFmpeg (`brew install ffmpeg`).

## Telegram-бот

После установки зависимостей, FFmpeg и загрузки трёх моделей создайте бота командой `/newbot` в [@BotFather](https://t.me/BotFather). В каталоге проекта скопируйте шаблон настроек и укажите полученный токен в `TELEGRAM_BOT_TOKEN` в файле `.env`.

```sh
cp .env_example .env
```

Запустите бота на Mac с доступом к Metal и оставьте процесс работающим. Он получает сообщения через long polling и вызывает модели напрямую.

```sh
.venv/bin/python telegram_bot.py
```

Откройте личный чат с ботом и нажмите **Старт**.

| Задача | Что отправить | Что придёт в ответ |
| --- | --- | --- |
| Обычная озвучка | Текст сообщением или файл `.txt` в UTF-8 | MP3 для прослушивания в чате |
| Субтитры | MP4 или MOV как видео или документ | Файл `subtitles.srt` с таймкодами. Если речь не обнаружена, бот сообщит об этом |
| Озвучка своим голосом | `/clone`, затем голосовое сообщение или аудиофайл, затем текст или `.txt` | MP3 с голосом из образца |

Для образца подойдёт 5–15 секунд чистой речи. Бот использует первые 15 секунд и запоминает идентификатор записи в памяти для следующих текстов в этом чате. Команды `/speak`, `/subtitles`, `/start` и перезапуск сбрасывают выбор голоса. Скачанные записи и результаты удаляются из временного каталога после каждого запроса.

Все настройки перечислены в `.env_example`. `BOT_MAX_TEXT_CHARS` задаёт максимальную длину одного текста, по умолчанию 12 000 символов. Облачный Telegram Bot API позволяет боту скачивать вложения до 20 МБ и отправлять MP3 до 50 МБ. [Лимит загрузки](https://core.telegram.org/bots/api#file) · [Отправка аудио](https://core.telegram.org/bots/api#sendaudio)

## Командная строка

```sh
.venv/bin/python voice.py speak 'Привет! Это локальная озвучка.' --language russian
.venv/bin/python voice.py speak --file text.txt --language russian --voice ryan --output outputs/narration.wav
.venv/bin/python voice.py voices
.venv/bin/python transcribe.py recognize /path/to/recording.m4a --language russian
```

`--file -` читает текст из stdin. По умолчанию используется голос `vivian`, язык определяется автоматически, файл с уникальным именем сохраняется в `outputs/`. Команда печатает абсолютный путь к WAV. Существующие файлы сохраняются, при совпадении имени команда возвращает ошибку.

`transcribe.py recognize` печатает абсолютный путь к расшифровке в `outputs/`. В тексте указаны время начала и конца каждого распознанного фрагмента. Если опустить `--language`, модель определит язык автоматически.

## MCP для Codex

Проектная конфигурация Codex запускает `mcp_server.py` через `.venv/bin/python` по stdio. Если перенесёте проект, обновите абсолютные пути в `.codex/config.toml`. Проверить регистрацию из каталога проекта:

```sh
codex mcp get qwen-tts
```

В новом чате Codex можно попросить: «Озвучь через qwen-tts: Привет! Как у тебя дела?» [Настройка MCP в Codex](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

- `list_voices` возвращает голоса, языки и параметры по умолчанию.
- `synthesize_speech` принимает `text` и необязательные `voice`, `language`. Возвращает абсолютный путь к новому WAV в `outputs/`, длительность и частоту дискретизации.
- `synthesize_speech_voxcpm2` принимает `text` и определяет язык по тексту. Для клонирования передайте путь к локальному WAV в `reference_audio_path`. Если указать точную расшифровку образца в `reference_text`, модель продолжит его подачу. Без расшифровки можно задать подачу в `instruct`. Если образца нет, `instruct` задаёт характер нового голоса.
- `transcribe_speech` принимает `audio_path` и необязательный `language` (например, `russian`, `english` или `auto`). Возвращает путь к расшифровке, длительность записи и языки фрагментов. Короткая расшифровка также приходит в `text`. Если `text` равен `null`, полную расшифровку можно прочитать по `path`.
- `create_subtitles` создаёт редактируемый SRT и MP4 с вшитыми субтитрами.

Для автосуммаризации в новом чате Codex можно попросить «Расшифруй `/path/to/meeting.m4a` через `qwen-tts` и кратко выпиши решения и задачи». Сервер распознаёт запись локально, а Codex составляет резюме по расшифровке.

### Субтитры к видео

В новом чате Codex можно попросить «Через `qwen-tts` добавь к `/path/to/video.mp4` русские субтитры внизу, жёлтым текстом на полупрозрачной чёрной подложке. Верни видео и SRT». Пример параметров вызова `create_subtitles`:

```json
{
  "video_path": "/path/to/video.mp4",
  "language": "russian",
  "timing": {"max_chars_per_line": 32, "max_lines": 2, "max_cue_seconds": 3.5},
  "style": {"position": "bottom", "font_size": 56, "text_color": "#FFDD00", "background_opacity": 0.65}
}
```

- `language` по умолчанию равен `auto`. Qwen3-ASR распознаёт речь в первой звуковой дорожке. Время показа определяется приблизительно по паузам и длине текста.
- `render_video: false` сохраняет только SRT. Чтобы использовать готовый или отредактированный SRT в UTF-8, передайте его путь в `subtitles_path`.
- `timing` задаёт длину строк, число строк и максимальную длительность автоматически созданной реплики. `offset_seconds` сдвигает любые субтитры на указанное число секунд. Отрицательное значение сдвигает реплики раньше.
- `style` задаёт внешний вид вшитых субтитров. Доступны `font_path` (путь к TTF, OTF или TTC), `font_size`, `position` (`top`, `center`, `bottom`), `vertical_margin`, `horizontal_margin`, `text_color`, `outline_color`, `outline_width`, `background_color` и `background_opacity` (от 0 до 1). Цвета задаются в формате `#RRGGBB`. Размеры указаны для высоты кадра 1080 px и масштабируются вместе с видео.
- `output_dir` задаёт каталог для результатов. По умолчанию файлы сохраняются в новой папке внутри `outputs/`. Ответ содержит `subtitles_path`, `video_path`, `cue_count`, `duration_seconds` и `languages`. Если реплик в пределах видео нет, сохраняется пустой SRT, а `video_path` равен `null`.

Для обновления существующего окружения выполните `.venv/bin/python -m pip install -r requirements.txt` и откройте новый чат Codex, чтобы он перечитал список инструментов MCP.
