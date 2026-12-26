---
name: youtube-summary
description: Use when a message starts with /youtube-summary, or Max gives a YouTube link and asks for a summary, саммари, конспект or выжимка of the video.
---

# /youtube-summary

## 1. Выгрузить субтитры

Подставь ссылку и запусти:

```bash
URL='<ссылка>'
DIR=$(mktemp -d)
VIDEO_LANG=$(yt-dlp --no-playlist --skip-download --print '%(language)s' "$URL") &&
yt-dlp --no-playlist --skip-download --write-subs --write-auto-subs \
  --sub-langs "$VIDEO_LANG,$VIDEO_LANG-orig" --sub-format json3 \
  -o "$DIR/%(title).100B.%(ext)s" "$URL"
find "$DIR" -name '*.json3' | while read -r f; do
  jq -r '[.events[]?.segs[]?.utf8] | join("")' "$f" > "${f%.json3}.txt"
done
find "$DIR" -name '*.txt' -size +0
```

- Файлов два — бери тот, что без `-orig`.
- Язык видео `NA` или файлов нет — посмотри `yt-dlp --list-subs "$URL"` и скачай субтитры на языке оригинала, указав
  его в `--sub-langs`.

**Ошибка скачивания** — обнови yt-dlp (`brew upgrade yt-dlp`) и повтори один раз.

**Субтитров нет или они так и не скачались** — переходи к распознаванию.

## 2. Нет субтитров — распознать аудио через Whisper

Сначала проверь, что Whisper установлен:

```bash
command -v whisper-cli; ls ~/whisper-models/ggml-*.bin
```

**Нет программы или модели** — ничего не устанавливай и не скачивай. Остановись и напиши Максу, чего именно не хватает:
«Установи Whisper. Если не знаешь как, давай обсудим».

**Всё на месте** — запусти в фоне (`run_in_background`), распознавание длинного видео занимает минуты:

```bash
URL='<ссылка>'
MODEL='<путь к модели из проверки>'
DIR=$(mktemp -d)
yt-dlp --no-playlist -f 'bestaudio/best' -x --audio-format wav --postprocessor-args 'ffmpeg:-ar 16000 -ac 1' \
  -o "$DIR/audio.%(ext)s" "$URL" &&
whisper-cli -m "$MODEL" -l auto -np -otxt -of "$DIR/audio" -f "$DIR/audio.wav" >/dev/null &&
echo "$DIR/audio.txt"
```

**Ошибка скачивания** — если yt-dlp ещё не обновлял, обнови и повтори один раз.

**Всё равно не вышло** — остановись и напиши об этом Максу: что именно не вышло и текст ошибки. Не пересказывай видео по
названию, описанию или памяти.

## 3. Сделать summary

Прочитай текст субтитров или распознанный текст целиком: через Read, диапазонами по 600 строк (`offset`, `limit`) до конца файла. Bash длинный
вывод обрезает, а Read файла больше 40 КБ за один раз блокирует хук.

Сделай summary и отправь его в ответ в виде markdown.
